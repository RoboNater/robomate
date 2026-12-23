# Testing time and waits (#365, #367)

robomate's own test policy for anything that depends on time passing. It
applies to every test in `tests/`. Agents working on other repositories
don't need it, so it is not in `guides/`.

A test whose result depends on how much real time passes while it runs is
flaky: it passes on a fast host and fails on a loaded one. Windows CI is our
slowest host, so that is where these tests fail first. Widening the budget
only moves the failure to a slower day (#260).

## The rules

1. **Fake time for anything the code under test enforces.** A lease, a
   closeout window, the loss grace, a stall threshold: if the hub decides
   something when a deadline passes, the test puts that deadline on the
   `frozen_clock` fixture and passes it with `frozen_clock.advance(seconds)`.
   The deadline then passes exactly when the test says, on any host.
2. **Real time only as a generous bound that catches hangs.** A wait that
   needs a bound uses `LIVENESS_S` (60 s). A passing test never comes near
   it. It costs time only when a test is already failing, so never shorten it
   to make a test faster.
3. **Wait for conditions, not durations.** To wait for another task, a
   background thread or a subprocess, wait until the state you need is there,
   with `wait_until`. Never `sleep(x)` and then assert on what the other side
   did in `x`.
4. **No fixed short literals as hang guards.** A `timeout_s=0.8` hold or a
   `wait_for(..., 2)` that exists only so a broken test doesn't hang is a
   budget in disguise. Use `LIVENESS_S`.
5. **Count, don't time.** Don't assert that something took at least or at
   most some real duration. Even a lower bound can fail: on Windows CI a
   50 ms `time.sleep` measured 46 ms on `time.monotonic()` (#367). To show
   that a delay or a wait happened, record the calls, for example by
   patching `time.sleep`, as `tests/test_timing.py` does for the probe. The
   one exception is a lower bound on a timeout that the code under test
   enforces by checking its deadline against the same `time.monotonic()`
   the test reads, as `wait_until` and the hub's holds do. That file asserts
   that `wait_until` waited at least its timeout before failing. Timing a
   requested `time.sleep` doesn't qualify, because nothing checks a deadline
   there; that was #367's mistake. An upper bound is never safe, not even
   on the same clock: the process or event loop can resume well after the
   deadline. Any upper bound stays the `LIVENESS_S` hang guard.

A `timeout_s=0` hold is not a wait: it reads the current state and returns
at once, so it is fine.

## The tools

All live in [`tests/timing.py`](../../tests/timing.py) and
[`tests/conftest.py`](../../tests/conftest.py). Import them in any test file:

```python
from timing import LIVENESS_S, FrozenClock, wait_until
```

| Tool | What it does |
|---|---|
| `frozen_clock` fixture | A `FrozenClock`, installed by default on this test's `app` / `hub_store` and `store`. Both store clocks stand still until `frozen_clock.advance(seconds)`. Explicit opt-out with `@pytest.mark.real_clock`. |
| `frozen_clock.install(store)` | Drive another store's clocks from the same clock, such as a restarted app's: `frozen_clock.install(restarted.state.store)`. |
| `await wait_until(condition, what)` | Re-reads `condition()` every 10 ms, yielding to the event loop, and returns its value once it is truthy. After `LIVENESS_S` it fails with `timed out after 60 s waiting until <what>`. Write `what` so that sentence reads well. |
| `wait_until_sync(condition, what)` | The same for synchronous tests, such as ones that drive a subprocess hub. |
| `LIVENESS_S` | 60 s: the hang bound for waits and for holds such as `await_assignment(timeout_s=LIVENESS_S)`. |
| `@pytest.mark.hub_settings(field=value)` | Overrides fields of the test hub's `HubSettings`. The test hub caps every hold at `max_wait_s=1.0`, so a test whose hold must last until a condition holds lifts it with `@pytest.mark.hub_settings(max_wait_s=LIVENESS_S)`. |
| `@pytest.mark.real_clock` | Opt out of the default `frozen_clock` on `store` and `hub_store`. |
| `ROBOMATE_TEST_DB_LATENCY_MS` | The slow-host probe; see below. |

`frozen_clock` is installed by default on `store` and `hub_store` (Stage 2, #368). Tests that specifically verify real-time behaviors (such as background heartbeat timer intervals) opt out with `@pytest.mark.real_clock`. Test hub settings also default `detect_host_pauses=False` (`HUB_DETECT_HOST_PAUSES`); tests specifically exercising pause recovery enable it explicitly.

### The two-clock rule

`HubStore` reads two clocks. `clock` is wall time: it stamps rows and decides
when leases and windows expire. `monotonic_clock` lets `_detect_pause` notice
a host pause: if wall time runs more than `CLOCK_JUMP_TOLERANCE_S` (5 s) ahead
of monotonic time between sweeps, the hub records `host_paused` and shifts
leases and closeout deadlines ([host standby](host-standby.md)).

So **never move only the wall clock.** `hub_store.clock = lambda: now +
timedelta(seconds=30)` or `MonotonicClock.advance(30)` looks like a host
pause, and the test then checks pause recovery instead of what it meant to.
`FrozenClock` drives both clocks from one value, and `advance` moves them
together. To measure an interval, read `frozen_clock.elapsed` or compare with
`pytest.approx`. Never subtract two `FrozenClock.monotonic()` readings and
compare exactly: `(start + e1) - (start + e0)` can differ from `e1 - e0` by a
rounding step (#375, #397).

One more case: between two sweeps, an advance longer than the sweep's
`lost_after_s` on both clocks is a `sweep_gap`, which the hub also treats as a
pause, by design. The first sweep after a store is created has no baseline,
so it never records one. To lose a silent worker after an earlier sweep,
advance in steps shorter than `lost_after_s` and sweep after each.

A served hub, one whose app lifespan runs, also sweeps in the background every
`sweep_interval_s` of real time, and with `frozen_clock` installed it judges
liveness in frozen time. A background pass can then land between an `advance`
and the heartbeat that covers it, and lose a worker the test meant to keep.
Park the loop (`sweep_interval_s=3600.0`, as the `settings` fixture does) and
sweep explicitly where the test checks liveness. Also keep the longest advance
since a worker's last heartbeat, counting the advance before its next one,
shorter than `lost_after_s` (#1115).

### Holds use real time

`HubStore._wait_for`, which times `await_assignment`, `ask_orchestrator` and
`wait_for_event` holds, measures their `timeout_s` with the module's
`monotonic()`, not the store's clocks. A frozen clock therefore never hangs a
hold: its timeout still runs out in real time
(`test_holds_time_out_in_real_time_on_a_frozen_clock` in
`tests/test_timing.py`). Give a hold that should end when a condition holds
`LIVENESS_S`, not a short budget.

How long a hold lasts depends on how the test reaches it:

| Hold | Its length |
|---|---|
| Over HTTP or MCP, with a timeout (`metadata.timeout_s`) | The timeout, capped at the test hub's `max_wait_s`: `TEST_MAX_WAIT_S`, 1.0 s. |
| Over HTTP or MCP, without one | `default_wait_s`: `TEST_WAIT_S`, 0.2 s. |
| Directly on the store: `store.await_assignment`, `await_reply`, `wait_for_event` | Exactly `timeout_s`. Neither the cap nor the default applies. |

The A2A protocol and orchestrator RPC dispatcher apply
`HubSettings.bounded_wait` with the caller's negotiated cap (§9.2). The store
takes its `timeout_s` as given. When a request omits the timeout, the hub
clamps its configured default. Raw A2A or RPC requests can omit the timeout.
The bridges send their own default as the requested value for an omitted
tool argument.

So an implicit hold is a 0.2 s budget in disguise. A test that sends a
`message/stream` question or `NEXT` with no `timeout_s` and then does the work
the hold is waiting for passes on a fast host only. It was
`test_manual_override_returns_terminal_task_to_question_stream` (#379 r2-2),
which failed 3 of 3 under the 100 ms probe once `await_reply` did one more
transaction per poll. A hold meant to last until a condition holds therefore
passes `timeout_s=LIVENESS_S`, and over HTTP or MCP also lifts the cap with
`@pytest.mark.hub_settings(max_wait_s=LIVENESS_S)`. Without the marker, the
hold still ends after 1 s. Directly on the store, passing `timeout_s=LIVENESS_S`
is enough. An audit of implicit holds must search the parsed code (for
example with Python's `ast` module), not a single line, so calls written
across several lines are included. Also check each call that passes the
method in a variable, or trace the helper that takes one: matching the
literal `"message/stream"` misses them.

**No `elapsed < N` as a fast-fail.** A test that holds for `LIVENESS_S` and
expects to be woken early may be tempted to assert `elapsed < 10.0` to prove
the hold didn't run out. That is an upper bound on real time, which rule 5
rules out: a loaded host can take longer than `N` and still be correct, and
`N` is a budget in disguise. It is also redundant. A hold that ran out returns
a timeout, so asserting the result you expect (`task_ended`, the terminal
state, the answer text) already fails when the wake-up was missed; the failure
costs `LIVENESS_S`, which rule 2 accepts. The two `elapsed < 10.0` assertions
in `tests/test_worker_client.py` (#379 r2-1) predate this rule; don't copy
them, and drop them when touching those tests.

### Wait for the behaviour, not a side effect that precedes it

A condition wait returns as soon as its condition is true. If the condition
is something the code under test does *before* the behaviour the test is
about, possibly in the same transaction, the wait can return before the
behaviour has run, and the test then passes without having exercised it.

`test_wake_loop_reports_pause_and_suppresses_expiry_and_stalls`
(`tests/test_sweeper.py`) is the example (#379 r3-1). It used to
`sleep(0.05)`; the first repair waited until the task's lease had moved.
`_detect_pause` shifts the lease in the same transaction that queues
`HOST_PAUSED`, so that wait was already satisfied before the sweeper loop had
swept even once. With the grace suppression removed from `HubStore.sweep`, the
old test failed 3 of 3 and the repaired one passed 3 of 3.

The behaviour there is "the loop keeps sweeping inside the grace period and
nothing expires", so the test waits for sweeps, by counting them:

```python
sweeps: list[float] = []
real_sweep = HubStore.sweep


def counted(self: HubStore, lost_after_s: float) -> list[EventRecord]:
    sweeps.append(lost_after_s)
    return real_sweep(self, lost_after_s)


monkeypatch.setattr(HubStore, "sweep", counted)  # HubStore uses slots
sweeper = start_sweeper(store, interval_s=0.01, lost_after_s=180)
...
after = len(sweeps)
await wait_until(lambda: len(sweeps) >= after + 3, "three sweeps after the pause")
```

The patch goes on the class: `HubStore` is a `@dataclass(slots=True)`, so
`monkeypatch.setattr(store, "sweep", ...)` fails with `AttributeError`. Count after the event that starts
the interval you care about (`after`), so sweeps that happened earlier don't
satisfy the wait. Then assert on the outcome, here that the lease was shifted, the
agent stayed `busy` and no stall episode opened.

To find the right condition, ask what the test would see if the code under
test did nothing from now on. If the wait would still return, it isn't waiting
for the behaviour.

### Tests that start a hub as a subprocess

Tests that run `robomate up`, `ls` or the `hub` entry point in another
process, such as `tests/test_main.py` and the `ls` tests in
`tests/test_cli.py`, can't reach that hub's clocks. They rely on condition
waits alone: wait with `wait_until_sync` until the process has done what the
test needs (a `/healthz` answer, a registry entry, a file), bounded by
`LIVENESS_S`, and don't assert on how long it took. The probe doesn't reach a
subprocess hub either.

A helper whose failure message carries diagnostics, such as `await_hub` in
`tests/test_cli.py`, which prints the process state, `hub.json`, the
startup stages `robomate up` marks on stderr and the hub's output, may keep
its own polling loop instead of `wait_until_sync`. The rule still applies to
its bound: `LIVENESS_S`, never a fixed budget (#372).

### Clock techniques for fixtures and edge cases

- **Capture the real `monotonic` at import when other tests fake the clock
  (#475).** A real-time watchdog or hang guard in a shared test helper must
  bind `from time import monotonic as _monotonic` at module import time rather
  than calling `time.monotonic()` through the `time` module attribute, as
  `Supervision._sweep` in [`tests/fake_harness.py`](../../tests/fake_harness.py)
  and `test_watchdog_ignores_patched_monotonic` in
  [`tests/test_agent_launcher.py`](../../tests/test_agent_launcher.py) do.
  Otherwise a test that patches `monkeypatch.setattr(time, "monotonic", lambda:
  1000.0)` shifts the clock under the already-running watchdog thread; on a CI
  runner with less than ~940 s of uptime (`started < 940`), `_monotonic() -
  started >= LIVENESS_S` fires immediately and kills healthy children (PR #472,
  PR #476).
- **Give each future-dated record its own "now".** When a test checks several
  cases with timestamps a few seconds in the future against wall-clock
  `datetime.now(UTC)`, compute `datetime.now(UTC)` fresh inside each iteration
  rather than reusing one timestamp captured at the top of the test, as
  `test_recorded_exit_allows_small_future_but_operator_stopped_at_stays_strict`
  in [`tests/test_agent_recovery.py`](../../tests/test_agent_recovery.py) does.
  On a loaded runner a 1 s future offset computed once before several calls can
  already be in the past by the time the assertion runs (#209 / PR #306).
- **Pin a known bad float base to reproduce a rounding flake.** When a float
  subtraction such as `(start + elapsed) - start` can round one ULP short for
  certain `time.monotonic()` bases, pin `frozen_clock.monotonic_start` to a base
  known to round short and assert the rounding property right next to the pin,
  as `test_mock_alice_drives_scaled_endurance_scenario` in
  [`tests/test_mock_alice.py`](../../tests/test_mock_alice.py) does:

  ```python
  frozen_clock.monotonic_start = 1.9817403483677638
  assert (
      frozen_clock.monotonic_start + ENDURANCE_LONG_WORK_S - frozen_clock.monotonic_start
      < ENDURANCE_LONG_WORK_S
  )
  ```

  This turns a ~2-in-100,000 float flake into a deterministic every-run
  reproduction without a soak loop, and the companion `assert` fails loudly if a
  constant change ever makes the pinned base stop exercising the rounding edge
  (#397 / PR #405).
- **Scope fake `asyncio.sleep` hooks to the caller, not the delay value (#1048).**
  A test that drives `WorkerHubClient._heartbeat_loop` by patching
  `worker_client.asyncio.sleep` must intercept only calls made directly by
  `_heartbeat_loop`, never by matching `delay == heartbeat_s`. Any HTTP retry
  backoff in `_request_with_retry` (including during shutdown `detach()` or a
  heartbeat's own retry inside `worker-heartbeat-<agent>`) also calls
  `worker_client.asyncio.sleep`, so a delay-equality hook deadlocks whenever a
  retry delay equals `heartbeat_s`. Use `HeartbeatTimer` in
  [`tests/timing.py`](../../tests/timing.py).

## In CI and review

CI runs the full suite under the probe twice on Linux: `probe` at 50 ms and `probe-100` at
100 ms. Both are required, along with `test` and `windows`. A reviewer also runs
each added or changed test file once at 250 ms, because 250 ms catches what 100 ms
misses: the real-time deadline that #380 fixed passed at 100 ms and failed every time
at 250 ms.

```sh
ROBOMATE_TEST_DB_LATENCY_MS=250 uv run --locked pytest <each added or changed test file>
```

Run without `-q` so the `db latency probe: 250 ms` header shows. A test that
keeps its deadlines on the frozen clock should pass at any latency, so a
failure at 250 ms is either a real-time dependency, which you fix by the
rules above, or a wait that hits `LIVENESS_S` from the sheer number of
transactions. Tell them apart by the failure message, and report a
`LIVENESS_S` timeout rather than raising the bound.

A full suite at 250 ms is too slow to require. Baseline on main at
`3e204e85a4efe440d20201b390261f9259c8d67a`: `ROBOMATE_TEST_DB_LATENCY_MS=250
uv run --locked pytest -n auto` without `-q` showed `db latency probe:
250 ms` and `1 failed, 2495 passed, 35 skipped in 1229.42s`, with the
failure `tests/test_mock_alice.py::test_mock_alice_drives_scaled_endurance_scenario`
(`TimeoutError`), not fixed in #392. #412 / PR #425 identified an outer
`LIVENESS_S` timeout from sheer transaction count and removed redundant
periodic sweeps, preserving the explicit frozen-clock sweeps and hang bound.
Heavy load can still exhaust that bound. If this `TimeoutError` signature
recurs, open a new follow-up issue referencing #412 / PR #425 with the
command, traceback naming the expired wait, transaction count and timings.
Classify it using the guidance above rather than raising the bound. The
AGENTS.md rule remains: a 250 ms failure in a touched test still blocks the
PR as a timing defect.

## Reproduce first: the slow-host probe, or the failing host

A timing flake is **not fixed until it has been reproduced, and the
repaired test passes under the same conditions**. A fix that was never seen
failing is a guess. For an in-process hub, reproduce it with the probe
described here. For a hub in a subprocess, which the probe can't reach, see
[Reproducing a subprocess-hub flake](#reproducing-a-subprocess-hub-flake).

The probe adds latency before each hub SQLite transaction in the test
process. It replaces `agent_hub.database.connect`, which
`agent_hub.database.database` calls once per transaction, with one that
sleeps first. The sleep blocks the event loop, as a slow disk does, because
the hub's SQLite calls are synchronous. It is off unless the variable is set,
and then adds nothing: the hub's own `connect` runs. pytest's header line
says which: `db latency probe: off` or `db latency probe: 50 ms`.

```sh
ROBOMATE_TEST_DB_LATENCY_MS=50 uv run --locked pytest tests/test_closeout.py -q
ROBOMATE_TEST_DB_LATENCY_MS=100 uv run --locked pytest tests/test_closeout.py -q
```

`-q` hides pytest's header, including the probe line; drop it when the log
must show the probe setting.

50 ms per transaction is harsher than CI, so treat thresholds as rough; what
matches the CI history is which tests fail. To repair a flaky test:

1. Run it with the probe at 30, 50 or 100 ms until it fails with the error CI
   showed. Record the command and the failure lines.
2. Find each place the test depends on real time: a deadline the hub enforces
   while the test steps through it, a `sleep` before an assertion, a short
   hold or `wait_for` timeout, a store clock replaced by hand.
3. Apply the rules: name `frozen_clock`, replace each enforced deadline's real
   wait with `advance`, each sleep-then-assert with `wait_until`, each short
   guard with `LIVENESS_S`. Change the test, not production code; if
   production code must change, say why in the PR (AGENTS.md).
4. Run it under the probe at 50 and 100 ms ten times each, stopping at the
   first failure, then once at 250 ms without `-q`, and report the count:

   ```sh
   for i in $(seq 10); do ROBOMATE_TEST_DB_LATENCY_MS=100 uv run --locked pytest tests/test_closeout.py -q || break; done
   # Only if the loops above passed:
   ROBOMATE_TEST_DB_LATENCY_MS=250 uv run --locked pytest tests/test_closeout.py
   ```
5. Passing is half the check for any regression test, especially when its point
   is that something does **not** happen: no loss, no expiry, no event. Such a
   test passes just as well if it never reaches the case it guards. Break the
   code that protects against it in a scratch copy of the checkout (remove the
   heartbeat, the grace suppression in `HubStore.sweep`, the expiry guard), run
   the test, and confirm it fails. robomate's scratch-copy recipe is
   [`regression-check.md`](regression-check.md). If it still passes, it is
   vacuous: change
   what it waits for or counts (see [Wait for the behaviour](#wait-for-the-behaviour-not-a-side-effect-that-precedes-it))
   until the mutation fails it. Name the mutation, and the failure it
   produced, in the PR. Isolate the layer the test claims to cover: a negative
   case needs input that is valid except for the rule under test, and with
   overlapping safeguards the fallback must be neutralized. If a validator
   rejects a malformed value in a shape check before the range check the test
   targets, the test proves the shape rule; make the value well-formed and out
   of range, and neutralize the shape check if it still fires first
   ([guides/reviewer.md step 4](../../guides/reviewer.md)). Reading the test
   doesn't substitute: the first #354
   liveness test passed with every heartbeat removed, because all its sweeps
   fell inside the first pause's grace (#379 r1-1), and only deleting the
   heartbeats showed it. For the role-guide form of this check, see
   [guides/implementer.md step 5](../../guides/implementer.md) (demonstrate each
   new regression test fails without the fix in a CI-like checkout) and
   [guides/reviewer.md step 4](../../guides/reviewer.md) (independently confirm
   at least one).

### Reproducing a subprocess-hub flake

A hub started by `robomate up` or the `hub` entry point runs in another
process, so the probe adds nothing there. Reproduce the failure under the
conditions that produce it, in one or more of these ways:

- **Native Windows under load.** Run the test in a loop while a full
  `uv run --locked pytest -n auto` suite runs alongside it, or run two full
  suites at once, each in its own clone, as #365's acceptance does.
- **A CI recurrence that names the cause.** A failure message that only says
  "did not start" or "assert False" shows that the flake exists, not why.
  First make the failure say where the time went: the process state, the
  files and registry entries the test waits for, and the stage the
  subprocess reached. Then the next recurrence is evidence.
- **A controlled delay at the stage the evidence names.** Delaying that one
  step shows that the repaired test waits for the condition rather than for
  a duration. A test-only hook like this must be off by default, as the
  probe is, and the PR must name it. To add the delay without a hook in the
  repository, put a `sitecustomize.py` in a scratch directory outside the
  worktree, on `PYTHONPATH`, gated by an environment variable. The subprocess
  hub inherits the environment, so the delay reaches it, and with the
  variable unset nothing happens. It loads at interpreter start, so it can
  also patch a function that production imports by name. Print the hook in
  the PR so a reader can recreate it (PR #418, #420). A reviewer can use the
  same shim for a mutation check that must not edit a production file
  (`guides/reviewer.md`, step 4).

The fix is done when the PR names the cause from that evidence and shows the
repaired test passing under the same conditions. A run of local passes alone
is not enough on a host where the test rarely fails. #350 failed 0 times in
60 local runs on Linux while Linux CI kept hitting it.

## Worked example: `test_isolated_collection_scenario`

`tests/test_closeout.py::test_isolated_collection_scenario` turned main's
Windows check red (#365). Under the probe it failed both ways CI did: at
50 ms, `ConflictError: closeout submission window has ended for this author`
at charlie's `submit_closeout_report`; at 100 ms, `KeyError:
'closeout_requested'` at charlie's `await_assignment`, in both
parametrizations.

**Before** (main at `2d344c5`, abridged):

```python
async def test_isolated_collection_scenario(app, hub_store, settings, crash):
    ...
    pending = asyncio.create_task(call(servers[0], "await_assignment", timeout_s=0.8))
    await asyncio.sleep(0.01)
    requested = await call(alice, "request_closeout_reports", run_id=run_id, timeout_s=1)
    ...
    if crash:
        now = hub_store._now()
        hub_store.clock = lambda: now + timedelta(seconds=1.1)
        await workers[0].heartbeat()
        hub_store.sweep(0.5)
```

Its real-time dependencies:

- The closeout window (`timeout_s=1`) ran on the store's real clock while
  the test stepped through it. On a slow host it closed before charlie read
  the request (the `KeyError`) or submitted (the `ConflictError`).
- bob's hold had a 0.8 s budget, and the test hub's 1 s ceiling capped it
  anyway.
- `asyncio.sleep(0.01)` guessed that bob's hold was parked by then.
- The crash branch moved only the wall clock.

**After:**

```python
WINDOW_S = 100  # on the frozen clock: part of the scenario, not a budget


@pytest.mark.parametrize("crash", [False, True])
@pytest.mark.hub_settings(max_wait_s=LIVENESS_S)
async def test_isolated_collection_scenario(app, hub_store, settings, frozen_clock, crash):
    ...
    pending = asyncio.create_task(call(servers[0], "await_assignment", timeout_s=LIVENESS_S))
    await wait_until(lambda: holding(hub_store, "bob"), "bob's hold is parked")
    requested = await call(alice, "request_closeout_reports", run_id=run_id, timeout_s=WINDOW_S)
    ...
    if crash:
        frozen_clock.advance(max(WINDOW_S, settings.lost_after_s) + 1)
        await workers[0].heartbeat()
        hub_store.sweep(settings.lost_after_s)
    ...
    restarted = create_app(settings)
    frozen_clock.install(restarted.state.store)
```

- The window and the loss grace run on the frozen clock. They pass only at
  `advance`, which the crash branch uses to lose charlie and expire the
  window; the other branch never advances, so the window stays open however
  slow the host is.
- bob's hold and the wait for it are bounded by `LIVENESS_S`; the marker
  lifts the 1 s ceiling.
- `holding` reads the hub's activity tracker for bob's parked
  `await_assignment` hold, replacing the sleep.
- The restarted app shares the frozen clock.

The repaired test passed 10 of 10 runs of `tests/test_closeout.py` at 50 ms
and at 100 ms.
