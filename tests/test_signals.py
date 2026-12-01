import asyncio
from threading import Thread

from agent_hub.signals import (
    EVENT_KEY,
    STOPPED,
    Signals,
    context_key,
    task_key,
    wait_or_stop,
)
from timing import LIVENESS_S


def test_keys_are_distinct_per_subject() -> None:
    assert context_key("c1") != context_key("c2")
    assert task_key("t1") != context_key("t1")
    assert EVENT_KEY not in {context_key("c1"), task_key("t1")}


async def test_notify_wakes_a_subscriber() -> None:
    signals = Signals()

    with signals.subscribe("k") as woken:
        assert signals.waiting("k") == 1
        signals.notify("k")
        await asyncio.wait_for(woken.wait(), LIVENESS_S)

    assert signals.waiting("k") == 0


async def test_notification_before_the_wait_is_not_lost() -> None:
    signals = Signals()

    with signals.subscribe("k") as woken:
        # Subscribing first is what makes the read-then-wait sequence safe.
        signals.notify("k")
        await asyncio.wait_for(woken.wait(), LIVENESS_S)


async def test_notify_without_subscribers_is_a_no_op() -> None:
    signals = Signals()

    signals.notify("nobody")

    assert signals.waiting("nobody") == 0


async def test_notify_from_another_thread_reaches_the_owning_loop() -> None:
    signals = Signals()

    with signals.subscribe("k") as woken:
        writer = Thread(target=signals.notify, args=("k",))
        writer.start()
        await asyncio.wait_for(woken.wait(), LIVENESS_S)
        writer.join()


async def test_begin_shutdown_wakes_every_subscriber() -> None:
    signals = Signals()
    assert not signals.shutting_down()

    with signals.subscribe("a") as first, signals.subscribe("b") as second:
        signals.begin_shutdown()
        await asyncio.wait_for(first.wait(), LIVENESS_S)
        await asyncio.wait_for(second.wait(), LIVENESS_S)

    assert signals.shutting_down()


async def test_a_subscriber_registered_after_shutdown_starts_woken() -> None:
    signals = Signals()
    signals.begin_shutdown()

    with signals.subscribe("late") as woken:
        # A hold that starts while the hub is already stopping must not block;
        # it sees the flag and returns its timeout result at once (#522).
        await asyncio.wait_for(woken.wait(), LIVENESS_S)

    assert signals.shutting_down()


# -- work that has no timeout result to return (#764) ------------------------


async def test_wait_or_stop_returns_the_works_result() -> None:
    signals = Signals()

    async def work() -> str:
        return "done"

    assert await wait_or_stop(signals, work()) == "done"


async def test_wait_or_stop_cancels_work_when_shutdown_begins() -> None:
    signals = Signals()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def work() -> str:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("unreachable")

    waiting = asyncio.create_task(wait_or_stop(signals, work()))
    await asyncio.wait_for(started.wait(), LIVENESS_S)
    signals.begin_shutdown()

    assert await asyncio.wait_for(waiting, LIVENESS_S) is STOPPED
    assert cancelled.is_set()


async def test_wait_or_stop_never_starts_work_after_shutdown() -> None:
    signals = Signals()
    signals.begin_shutdown()
    ran = False

    async def work() -> None:
        nonlocal ran
        ran = True

    assert await wait_or_stop(signals, work()) is STOPPED
    assert not ran
