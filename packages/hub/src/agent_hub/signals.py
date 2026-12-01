"""In-process wakeups for the hub's held requests.

The hub holds a worker's request open until Alice acts. Alice's tools run in
the same process (spec §2: one process for hub and Alice's MCP server), so a
write can hand the waiter its wakeup directly instead of the waiter polling
SQLite on a timer.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from threading import Lock


def context_key(context_id: str) -> str:
    """Wakeup key for anything addressed to one agent's A2A context."""

    return f"context:{context_id}"


def task_key(task_id: str) -> str:
    """Wakeup key for anything addressed to one task."""

    return f"task:{task_id}"


EVENT_KEY = "events"
"""Wakeup key for Alice's inbox."""

TIMELINE_KEY = "timeline"
"""Wakeup key for read-only operator timeline followers."""

STOP_KEY = "shutdown"
"""Wakeup key for a wait that only needs to end when the hub starts stopping.

`begin_shutdown` wakes every waiter whatever its key. This key keeps such a
wait apart from the store's own keys, which are notified for other reasons.
"""


@dataclass(frozen=True, slots=True)
class _Waiter:
    """One held request, bound to the loop its event belongs to."""

    loop: asyncio.AbstractEventLoop
    event: asyncio.Event

    def wake(self) -> None:
        # A writer may be a synchronous caller on another thread, and
        # asyncio.Event.set is not thread-safe. Hopping through the owning loop
        # costs nothing when the writer is already on it.
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            self.event.set()
        else:
            with suppress(RuntimeError):
                self.loop.call_soon_threadsafe(self.event.set)


class Signals:
    """A registry of waiters, keyed by what they are waiting for."""

    def __init__(self) -> None:
        self._waiters: dict[str, set[_Waiter]] = {}
        self._lock = Lock()
        self._shutdown = False

    @contextmanager
    def subscribe(self, key: str) -> Iterator[asyncio.Event]:
        """Register a waiter for `key` and unregister it on the way out.

        Subscribe before reading state: a notification that lands between the
        read and the wait then sets the flag rather than being lost.
        """

        waiter = _Waiter(loop=asyncio.get_running_loop(), event=asyncio.Event())
        with self._lock:
            self._waiters.setdefault(key, set()).add(waiter)
            shutting_down = self._shutdown
        if shutting_down:
            # The caller is on the waiter's own loop, so setting the event
            # directly is safe. A hold that begins during shutdown returns its
            # timeout result instead of waiting out a deadline (#522).
            waiter.event.set()
        try:
            yield waiter.event
        finally:
            with self._lock:
                waiters = self._waiters.get(key)
                if waiters is not None:
                    waiters.discard(waiter)
                    if not waiters:
                        del self._waiters[key]

    def notify(self, key: str) -> None:
        """Wake every waiter registered for `key`. No-op when there are none."""

        keys = (key,) if key == TIMELINE_KEY else (key, TIMELINE_KEY)
        with self._lock:
            waiters = [w for k in keys for w in self._waiters.get(k, ())]
        for waiter in waiters:
            waiter.wake()

    def waiting(self, key: str) -> int:
        """Return how many waiters `key` currently has (diagnostics, tests)."""

        with self._lock:
            return len(self._waiters.get(key, ()))

    def begin_shutdown(self) -> None:
        """Wake every store waiter so a stopping hub ends their holds promptly.

        The process is going away, so each hold returns its normal timeout
        result to its caller instead of being cancelled by the server after
        `timeout_graceful_shutdown`, which logs an ASGI traceback (#522).
        Idempotent: once set, every later waiter also sees `shutting_down`.
        """

        with self._lock:
            self._shutdown = True
            waiters = [waiter for waiters in self._waiters.values() for waiter in waiters]
        for waiter in waiters:
            waiter.wake()

    def shutting_down(self) -> bool:
        """Whether `begin_shutdown` has been called (a hold must return now)."""

        with self._lock:
            return self._shutdown


class Stopped:
    """`wait_or_stop`'s answer when shutdown began before the work finished."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "STOPPED"


STOPPED = Stopped()


async def wait_or_stop[T](
    signals: Signals, work: Awaitable[T], *, key: str = STOP_KEY
) -> T | Stopped:
    """Await `work`, or cancel it and return `STOPPED` when the hub starts stopping.

    `HubStore._wait_for` can return its normal timeout result on shutdown
    because a hold has one (#522). Work that has no such result, such as a
    forge query, ends here instead: the server's graceful-shutdown grace period
    is short, and a task still running when it expires is cancelled and logged
    as an ASGI error. The caller decides what a stopped wait means for it
    (#764).

    The work runs in its own task, so stopping cancels it and its own cleanup
    (for example killing a `gh` child) runs before this returns.
    """

    task = asyncio.ensure_future(work)
    with signals.subscribe(key) as woken:
        if signals.shutting_down():
            # The task has not run yet; cancel it before its first step so no
            # work starts while the hub is stopping.
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return STOPPED
        stopper = asyncio.ensure_future(woken.wait())
        try:
            done, _ = await asyncio.wait((task, stopper), return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            task.cancel()
            stopper.cancel()
            await asyncio.gather(task, stopper, return_exceptions=True)
            raise
        stopper.cancel()
        await asyncio.gather(stopper, return_exceptions=True)
        if task in done:
            return task.result()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return STOPPED
