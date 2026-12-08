"""The bus clock's loop survives one failed round and says so as state ([CXC-SOB-TICK-SURVIVES]).

``BusClock.loop_failures`` and ``last_loop_error`` are the clock's own health: a clock that is up but
failing says so there (the exception TYPE name, never its message). The driver thread here is the real
one; the fault is the loop's own work (the due-time lookup), not a subscriber, which ``tick_once``
isolates by itself.
"""
from __future__ import annotations

import threading
import time

from composebus.bus_clock import BusClock


def _wait_for(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.005)
    return pred()


def test_a_failed_round_is_counted_and_named_then_cleared_by_the_next_good_round():
    calls: list[float] = []
    clock = BusClock()
    clock.attach(lambda now: calls.append(now), interval=0.02)
    real = clock._next_due
    failing = threading.Event()
    failing.set()

    def due():
        if failing.is_set():
            raise OSError(5, "injected: the loop's own work failed")
        return real()

    clock._next_due = due
    assert clock.loop_failures == 0 and clock.last_loop_error is None
    clock.start()
    try:
        # the loop SURVIVES the exception and says so as state
        assert _wait_for(lambda: clock.loop_failures >= 2), "the failed rounds were not counted"
        assert clock.last_loop_error == "OSError"        # the type name only
        assert clock._thread.is_alive()
        failing.clear()
        # the next good round clears the count and the clock ticks again
        assert _wait_for(lambda: clock.loop_failures == 0), "the count was not cleared by a good round"
        assert _wait_for(lambda: len(calls) >= 2), "the clock did not tick after it recovered"
    finally:
        clock.stop()
