"""The clock a client runs every timer from: `now()` (monotonic seconds), `time()` (epoch seconds, or
None when not known) and `call_later(delay_s, fn)` returning a handle with `cancel()`.

`RealClock` runs its timers on ONE daemon thread, each through `guarded_tick`, so a timer that
raises is logged and the next one still runs ([CXC-SOB-TICK-SURVIVES])."""
from __future__ import annotations

import heapq
import itertools
import threading
import time

from composebus.tick import guarded_tick


class Timer:
    def __init__(self, fn):
        self.fn = fn
        self.cancelled = False

    def cancel(self):
        self.cancelled = True


class RealClock:
    def __init__(self, name: str = "bcc-clock"):
        self.name = name
        self._heap: list = []
        self._order = itertools.count()
        self._cond = threading.Condition()
        self._thread: threading.Thread | None = None
        self._closed = False

    def now(self) -> float:
        return time.monotonic()

    def time(self) -> float:
        return time.time()

    def call_later(self, delay_s: float, fn) -> Timer:
        timer = Timer(fn)
        with self._cond:
            self._closed = False
            heapq.heappush(self._heap, (self.now() + max(0.0, delay_s), next(self._order), timer))
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name=self.name, daemon=True)
                self._thread.start()
            self._cond.notify()
        return timer

    def close(self, timeout: float = 2.0) -> None:
        """Drop every pending timer and end the thread (a later call_later starts a new one)."""
        with self._cond:
            self._closed = True
            self._heap.clear()
            self._cond.notify()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def _due(self):
        """-> (timer to run or None, seconds to wait or None); call with the condition held."""
        if not self._heap:
            return None, None
        due, _, timer = self._heap[0]
        wait = due - self.now()
        if wait > 0:
            return None, wait
        heapq.heappop(self._heap)
        return timer, 0

    def _run_one(self) -> None:
        with self._cond:
            timer, wait = self._due()
            if timer is None:
                self._cond.wait(wait if wait is not None else 1.0)
                return
        if not timer.cancelled:
            timer.fn()

    def _run(self) -> None:
        tick = guarded_tick(self._run_one, name="")
        while not self._closed:
            tick()
