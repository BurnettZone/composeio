"""The bus clock — ONE periodic driver, cadences supplied by DECLARATION.

WHY THIS EXISTS.  `_bus/time` was a single stale integer: `_publish_bus_time`
had exactly one caller repo-wide (`Bus.start()`), so it fired once at startup and
never again.  `Bus.publish_heartbeat()` was worse — it had NO caller at all, only
its own definition, while spec/01 described heartbeat-timeout-driven degraded
mode as working behaviour.  Both are periodic publishers, and neither was
periodic.

WHY IT IS A SEPARATE MODULE AND NOT A `threading.Timer` IN `bus.py`.  Three
reasons, in order of how much they cost when ignored:

1. THE CADENCE MUST COME FROM THE DECLARATION.
   By design, each
   namespace declares its own refresh interval.  `_bus/time` is the fleet's
   FIRST namespace that is periodic by construction, which makes it that
   decision's first real consumer.  A literal `1.0` in a timer call would make
   the declaration decorative on the exact case that is meant to prove it.  So
   the clock takes an interval from its caller, who reads it off the namespace.

2. ONE THREAD PER PROCESS, NOT ONE PER BUS.  There is one wall clock.  A
   process that builds forty buses (the test suite builds thousands) must not
   build forty threads, and a second periodic namespace landing next month must
   not add a third.  Subscribers each carry their own interval and fire on their
   own schedule; the thread sleeps until the next one of them is due.

3. IT MUST BE DRIVABLE WITHOUT SLEEPING.  `tick_once(now=...)` advances the
   clock deterministically, which is what lets the countdown service be tested
   as arithmetic instead of as a race.

TWO CLOCKS, TWO JOBS.  WHEN a subscriber is due is decided on the STEADY clock
(`time.monotonic()`), which nobody can set.  WHAT a subscriber is handed is the
WALL time (`time.time()`), because that is what `_bus/time` announces and what a
countdown subtracts from.  The wall clock gets set (a time server, a person, a
flat battery); a driver that asked it "has a second passed?" went silent for as
long as it was set back and fired everything at once when it was set forward.
So after the wall clock is set, the values handed over jump with it, and the
beat itself does not move.

  * A subscriber's next call is one interval after its last one, counted on the
    steady clock.  Nothing is caught up: after a pause of any length (a slow
    callback, a computer that slept) a subscriber is called once and goes on
    from there.  Where the steady clock stands still during sleep, the call
    that was pending comes that much later.
  * `tick_once(now=T)` is the caller's own time line.  T is handed to the
    subscribers as it is, and a subscriber is due when T is at least one
    interval past the value it was last handed.  No clock is read to decide it.
  * One thread calls the subscribers in turn, so a slow one makes the others
    late.  It is not hidden: a callback that takes longer than the finest
    declared interval is named in a warning, once a minute at most.

⛔ SUBSCRIBERS ARE HELD WEAKLY, and that is load-bearing rather than tidy.  A
caller that builds a bus and drops it without calling `stop()` would otherwise
leave a callback publishing into a dead bus for the life of the process.  Asking
3,539 tests and every future script to remember `stop()` is the kind of rule that
holds for a month.  A weak reference makes the collection structural.
"""
from __future__ import annotations

import functools
import logging
import math
import threading
import time
import weakref
from typing import Callable

logger = logging.getLogger("composeio.bus_clock")

#: Floor on the driver thread's period.  A subscriber may declare any cadence it
#: likes; this bounds how hard the ONE thread is allowed to spin, so a
#: mis-declared 1 ms interval degrades to jitter rather than to a busy loop that
#: starves the process it was supposed to serve.
MIN_PERIOD_S = 0.01

#: Fallback period when nothing is attached.  The thread parks at this cadence
#: rather than exiting, so an attach during a quiet moment does not have to
#: restart it.
IDLE_PERIOD_S = 1.0

#: The longest single sleep of the driver thread.  A due time further away than
#: this is reached in several sleeps, so no due time, however far off a caller's
#: `tick_once(now=...)` put it, is ever handed to the operating system as one
#: timeout it could refuse.
MAX_SLEEP_S = 60.0

#: A subscriber whose callback is slower than the finest declared interval is
#: named in a warning at most this often.
SLOW_WARNING_EVERY_S = 60.0


def is_cadence(interval: object) -> bool:
    """Whether *interval* can be a cadence: a finite number above zero.

    "Not a number" needs saying: it is neither above nor below anything, so a
    plain `interval <= 0` lets it through, and one due time made from it hides
    everybody else's.  A YAML file can spell it (`.nan`, `.inf`).
    """
    try:
        return math.isfinite(interval) and interval > 0
    except (TypeError, ValueError, OverflowError):
        return False


class _Subscriber:
    """One periodic callback and the interval IT declared.

    Bound methods are held as (weak object, function) rather than as a
    `weakref.WeakMethod` of convenience: the point is that the OWNER's lifetime
    governs, and a bound method is a fresh object on every attribute access, so
    a naive weakref to it would be dead before the first tick.
    """

    __slots__ = ("_ref", "_func", "interval", "_last", "_next", "_warned",
                 "__weakref__")

    def __init__(self, callback: Callable[[float], None], interval: float):
        if not is_cadence(interval):
            raise ValueError(
                f"clock interval must be a finite number > 0, got {interval!r}. Zero is not "
                f"'every tick', it is an undeclared cadence.")
        self.interval = float(interval)
        #: The value last handed to the callback (a wall time, or the caller's
        #: own time from `tick_once(now=...)`).  None until the first call.
        self._last: float | None = None
        #: The steady-clock time of the next call.  `schedule()` sets it.
        self._next: float = float("-inf")
        #: The steady-clock time of the last slow-callback warning.
        self._warned: float | None = None
        owner = getattr(callback, "__self__", None)
        if owner is not None:
            self._ref = weakref.ref(owner)
            self._func = callback.__func__
        else:
            # A plain function or closure: nothing owns it but the caller, so
            # hold it strongly. A closure attached by a caller that then drops
            # every reference is indistinguishable from one it means to keep.
            self._ref = None
            self._func = callback

    def alive(self) -> bool:
        return self._ref is None or self._ref() is not None

    def name(self) -> str:
        """The callback's name for a log line: the function's, or the class of
        a callable object.  Never a `repr`, which can print bound arguments.
        Whatever goes wrong in the caller's object, a text comes back."""
        try:
            func = self._func
            while isinstance(func, functools.partial):
                func = func.func
            named = func if hasattr(func, "__qualname__") else type(func)
            return f"{named.__module__}.{named.__qualname__}"
        except Exception:                                   # noqa: BLE001
            return "(its name cannot be read)"

    def schedule(self, steady: float) -> None:
        """The next call is one interval after *steady* (a steady-clock time)."""
        self._next = steady + self.interval

    def due(self, now: float) -> bool:
        """Due on the CALLER's time line: *now* against the value last handed."""
        if self._last is None:
            return True
        return (now - self._last) >= self.interval

    def due_steady(self, steady: float) -> bool:
        """Due on the steady clock.  A subscriber that was never called is due
        at any tick, as it always was."""
        return self._last is None or steady >= self._next

    def fire(self, now: float, steady: float | None = None) -> None:
        """Call the callback with *now*.  *steady* is the steady-clock time the
        call counts from; the period is counted from it BEFORE the callback
        runs, so one that raises is still due an interval later and not at
        once."""
        self._last = now
        if steady is not None:
            self.schedule(steady)
        if self._ref is None:
            self._func(now)
            return
        owner = self._ref()
        if owner is not None:
            self._func(owner, now)


class BusClock:
    """A single daemon thread driving every declared periodic publisher."""

    def __init__(self, *, autostart: bool = True):
        self._subs: list[_Subscriber] = []
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        #: Set when the schedule changed under a sleeping thread (an attach, a
        #: stop, a tick given by hand), so it works out its sleep again.
        self._wake = threading.Event()
        self._autostart = autostart
        self._loop_failures = 0
        self._last_loop_error: str | None = None
        # Both clocks are taken ONCE, here.  The steady clock decides when; the
        # wall clock is only ever read for the value that is handed over.
        self._steady: Callable[[], float] = time.monotonic
        self._wall: Callable[[], float] = time.time

    # --- registration --------------------------------------------------- #

    def attach(self, callback: Callable[[float], None], *,
               interval: float) -> None:
        """Register *callback* to be called every *interval* seconds.

        The interval is the CALLER's, read from whatever declared it.  This
        object deliberately knows nothing about namespaces: a clock that looked
        namespaces up would couple the driver to the thing being driven, and the
        countdown service — which is not a namespace at all — could not use it.

        The first call comes with the first tick after the attach: the thread
        ticks one *interval* from now at the latest, and sooner when another
        subscriber is due sooner.  From then on the calls are one *interval*
        apart on the steady clock.  The callback is handed the wall time
        (`time.time()`); see the module text for a time given by hand.

        An *interval* that is not a finite number above zero raises ValueError,
        and nothing is attached.
        """
        sub = _Subscriber(callback, interval)
        with self._lock:
            sub.schedule(self._steady())
            self._subs.append(sub)
            if self._autostart:
                self._ensure_thread()
        self._wake.set()

    def detach(self, callback: Callable[[float], None]) -> bool:
        """Remove a previously attached callback.  Idempotent."""
        target_owner = getattr(callback, "__self__", None)
        target_func = getattr(callback, "__func__", callback)
        with self._lock:
            for i, sub in enumerate(self._subs):
                owner = sub._ref() if sub._ref is not None else None
                if sub._func is target_func and owner is target_owner:
                    del self._subs[i]
                    return True
        return False

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            self._reap()
            return len(self._subs)

    @property
    def period(self) -> float:
        """The FINEST declared interval (never under the floor `MIN_PERIOD_S`).

        The thread does not tick at this period: it sleeps until the next
        subscriber is due.  This is the measure a callback is held to before it
        is reported as slow."""
        with self._lock:
            live = [s.interval for s in self._subs if s.alive()]
        if not live:
            return IDLE_PERIOD_S
        return max(MIN_PERIOD_S, min(live))

    @property
    def is_running(self) -> bool:
        t = self._thread
        return t is not None and t.is_alive()

    # --- driving --------------------------------------------------------- #

    def tick_once(self, now: float | None = None) -> int:
        """Fire every subscriber whose interval has elapsed.  Returns the count.

        A callback that raises is LOGGED AND SURVIVED.  One misbehaving periodic
        publisher must not stop the clock — that failure would take `_bus/time`,
        every heartbeat and every countdown down together, and the symptom
        (everything silently frozen) points at none of them.

        WITHOUT *now* (as the thread calls it): a subscriber is due when its
        interval has passed on the STEADY clock, and is handed the wall time.

        WITH *now*: the caller's own time line.  *now* is handed over as it is,
        and a subscriber is due when *now* is at least one interval past the
        value it was last handed (or it was never called).  No clock decides
        it.  For the thread, the subscriber's next call then lies as far from
        the present as *now* plus one interval lies from the wall time.
        A *now* that is not a number (NaN) raises ValueError; nobody is called.
        """
        if now is not None and math.isnan(now):
            raise ValueError("now must be a time, got NaN (not a number)")
        steady = self._steady()
        wall = self._wall()
        given = now is not None
        with self._lock:
            self._reap()
            if given:
                due = [s for s in self._subs if s.due(now)]
            else:
                due = [s for s in self._subs if s.due_steady(steady)]
        if given:
            steady += now - wall
        else:
            now = wall
        limit = self.period
        fired = sum(self._call(sub, now, steady, limit) for sub in due)
        if given:
            self._wake.set()
        return fired

    def start(self) -> None:
        with self._lock:
            self._ensure_thread()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        self._thread = None

    # --- internals -------------------------------------------------------- #

    def _reap(self) -> None:
        self._subs = [s for s in self._subs if s.alive()]

    def _ensure_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="composeio-bus-clock", daemon=True)
        self._thread.start()

    def _call(self, sub: _Subscriber, now: float, steady: float,
              limit: float) -> int:
        """Call one subscriber.  Returns 1 if its callback returned, else 0."""
        began = self._steady()
        try:
            sub.fire(now, steady)
            return 1
        except Exception as exc:                            # noqa: BLE001
            logger.error("bus clock subscriber raised: %s", exc)
            return 0
        finally:
            self._warn_if_slow(sub, self._steady() - began, limit)

    def _warn_if_slow(self, sub: _Subscriber, took: float,
                      limit: float) -> None:
        """One thread serves everyone, so a callback slower than the finest
        interval makes that subscriber late.  Say who, and for how long — once
        a minute for each at most, because it will be slow again next time.

        This runs on the thread that serves everyone, outside the `try` around
        the callback, so a log handler that raises is survived here."""
        if took <= limit:
            return
        at = self._steady()
        if sub._warned is not None and at - sub._warned < SLOW_WARNING_EVERY_S:
            return
        sub._warned = at
        name = sub.name()
        try:
            logger.warning(
                "bus clock subscriber %s took %.3f s, longer than the finest "
                "interval (%.3f s); every other subscriber waited for it",
                name, took, limit)
        except Exception:                                   # noqa: BLE001, S110
            pass

    def _next_due(self) -> float | None:
        """The earliest steady-clock due time, or None with no subscriber.
        Those whose owner is gone are dropped here, so they neither wake the
        thread nor pile up while nobody is due."""
        with self._lock:
            self._reap()
            times = [s._next for s in self._subs]
        return min(times) if times else None

    def _sleep_s(self) -> float:
        """How long the thread sleeps now: until the next due time, never less
        than the floor and never more than `MAX_SLEEP_S` in one go."""
        due = self._next_due()
        if due is None:
            return IDLE_PERIOD_S
        return min(MAX_SLEEP_S, max(MIN_PERIOD_S, due - self._steady()))

    @property
    def loop_failures(self) -> int:
        """How many loop rounds in a row failed (0 when the last round was good).
        The clock's own health, as state: a clock that is up but failing says so here."""
        return self._loop_failures

    @property
    def last_loop_error(self) -> str | None:
        """The exception TYPE name of the last failed loop round (never its message)."""
        return self._last_loop_error

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                if self._round():
                    return
                if self._loop_failures:
                    logger.warning("bus clock recovered after %d failed round(s)",
                                   self._loop_failures)
                    self._loop_failures = 0
            # ONE try/except of this package's own, behaving like source_bus.guarded_tick
            # (log thinned, survive, say so as state): composebus cannot import source_bus
            # ([CXC-SOB-TICK-SURVIVES]). tick_once isolates each subscriber; this covers the
            # loop's own work (the due times and the sleep), whose failure would otherwise
            # end the clock that feeds every heartbeat and `_bus/time`.
            except Exception as exc:                        # noqa: BLE001
                self._loop_failures += 1
                self._last_loop_error = type(exc).__name__
                n = self._loop_failures
                if n == 1:
                    logger.error("bus clock round failed (continuing): %r", exc, exc_info=True)
                elif n & (n - 1) == 0:
                    logger.error("bus clock has failed %d rounds in a row; last: %r", n, exc)
                self._stop.wait(MIN_PERIOD_S)               # a persistent fault must not spin

    def _round(self) -> bool:
        """One round of the loop. True when the clock was stopped."""
        # The sleep is worked out EVERY loop from the due times as they are
        # now, and an attach cuts it short, so a new subscriber is served on
        # its own interval without restarting the thread — which is what
        # makes a second periodic namespace a one-line addition.
        self._wake.wait(self._sleep_s())
        self._wake.clear()
        if self._stop.is_set():
            return True
        due = self._next_due()
        if due is not None and due <= self._steady():
            self.tick_once()
        return False


# --------------------------------------------------------------------------- #
# THE PROCESS-WIDE CLOCK
# --------------------------------------------------------------------------- #
_shared: BusClock | None = None
_shared_lock = threading.Lock()


def shared_clock() -> BusClock:
    """The one clock this process runs.

    Lazily built: importing `composeio.bus` must not start a thread, because
    plenty of importers (the CLI's `--help`, a config validator, a test that
    only inspects a namespace) never run a bus at all.
    """
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = BusClock()
        return _shared


def _reset_shared_clock_for_tests() -> None:
    """Tear the process clock down.  Named for its only legitimate caller."""
    global _shared
    with _shared_lock:
        if _shared is not None:
            _shared.stop()
        _shared = None
