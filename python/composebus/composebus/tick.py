"""The tick helpers: one periodic tick that survives its own failures
([REQ-PEER-TICK-HELPER]).

A loop that runs periodic work (a reconnect loop, a retry timer, a health
publisher) must not end the first time its work raises. These helpers are the
one way to write such a loop:

  * ``guarded_tick(fn)`` wraps one tick so an ``Exception`` in it is logged and
    counted, and the next tick runs;
  * ``park(stop, on_tick=...)`` blocks until ``stop`` is set, running a guarded
    tick once per poll;
  * ``start_tick_thread(name, period_s, tick, stop=...)`` runs ``park`` on a
    daemon thread.

They are ported from composeio's ``source_bus`` module, which re-exports them,
so a composebus-only process (a peer link, a bridge) and a composeio process use
the same objects. This module imports only the standard library and the
composebus namespace scope.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Dict, Optional

from composebus.namespace import Scope

logger = logging.getLogger("composebus.tick")

#: A source's health, as STATE: one namespace per source name.
HEALTH_NS_FORMAT = "_source/{name}/health"


def health_ns(name: str) -> str:
    """The namespace a named tick publishes its health on."""
    return HEALTH_NS_FORMAT.format(name=name)


def _publish_health(bus: Any, name: str, body: Dict[str, Any]) -> None:
    """Say a source's health on the bus, as a global STATE. Never raises: a
    failure to REPORT a failure must not end the loop it reports on."""
    try:
        ns = health_ns(name)
        bus.ensure_namespace(ns, engine_config="json", label=f"{name} tick health",
                             scope=Scope.GLOBAL)
        bus.publish_state(ns, body, source=name)
    except Exception:  # noqa: BLE001
        logger.debug("health publish for %s failed", name, exc_info=True)


def _is_power_of_two(n: int) -> bool:
    return n > 0 and n & (n - 1) == 0


class GuardedTick:
    """One periodic tick, guarded: the callable ``guarded_tick`` returns.

    Calling it runs the wrapped tick once. An ``Exception`` from the tick is
    logged (the first of a run of failures with its traceback, then one line at
    run lengths 2, 4, 8 and on), counted, and not raised, so the caller's loop
    goes on to its next tick; nothing is published in place of the failed
    tick's value. ``BaseException`` (a stop, ``KeyboardInterrupt``,
    ``SystemExit``) is not caught.

    ``failures`` is the read-only count of every failed call since the tick
    was made; it is never reset. The tick's owner publishes it where it keeps
    its health (a bridge's health state, ``PeerLink.tick_failures``).
    """

    def __init__(self, fn: Callable[[], Any], *, name: str = "", bus: Any = None):
        self._fn = fn
        self._name = name
        self._bus = bus
        self._lock = threading.Lock()
        self._failures = 0      # every failure since construction
        self._run = 0           # the current run of consecutive failures

    @property
    def failures(self) -> int:
        """How many calls of this tick have failed since it was made."""
        return self._failures

    @property
    def name(self) -> str:
        return self._name

    def __call__(self) -> None:
        name, bus = self._name, self._bus
        label = name or self._fn
        try:
            self._fn()
        except Exception as exc:  # noqa: BLE001 - the isolation boundary of ONE tick
            with self._lock:
                self._failures += 1
                self._run += 1
                run = self._run
            if run == 1:
                logger.error("[%s] tick failed (continuing): %r", label, exc, exc_info=True)
            elif _is_power_of_two(run):
                logger.error("[%s] tick has failed %d times in a row; last: %r",
                             label, run, exc)
            if bus is not None and name and _is_power_of_two(run):
                _publish_health(bus, name, {"state": "failing",
                                            "error": type(exc).__name__,
                                            "failures": run})
            return
        with self._lock:
            run = self._run
            self._run = 0
        if run:
            # Info, not a warning: the failures were already said at warning
            # level or above, and a recovery is good news.
            logger.info("[%s] tick recovered after %d failure(s)", label, run)
            if bus is not None and name:
                _publish_health(bus, name, {"state": "ok", "error": None, "failures": 0})


def guarded_tick(fn: Callable[[], Any], *, name: str = "", bus: Any = None) -> GuardedTick:
    """Wrap one periodic tick so an ``Exception`` in it never ends the loop.

    Returns a callable (a ``GuardedTick``) that runs ``fn`` once per call. A
    failed tick is logged (the first with its traceback, then at failure counts
    2, 4, 8 and on, so a persistent fault is not a line per tick), counted in
    the callable's read-only ``failures``, and the NEXT tick runs. Nothing is
    published in place of the failed tick's value.

    With ``bus`` and ``name`` given, the tick also says so as STATE on
    ``_source/<name>/health``: ``{"state": "failing", "error": <exception type>,
    "failures": n}`` at the first failure and at counts 2, 4, 8 and on, and
    ``{"state": "ok", "error": None, "failures": 0}`` at the first good tick
    after a failure. ``BaseException`` is not caught.
    """
    return GuardedTick(fn, name=name, bus=bus)


def park(stop: Optional[threading.Event] = None, *, poll_s: float = 1.0,
         on_tick: Optional[Callable[[], None]] = None,
         name: str = "", bus: Any = None) -> None:
    """Block until ``stop`` is set.

    ``stop=None`` creates a private Event and parks forever: the standalone
    case, where the process itself is the lifetime and Ctrl-C ends it. The wait
    is polled every ``poll_s`` seconds, so a ``KeyboardInterrupt`` lands
    promptly; on a daemon thread the Event wakes it at once.

    ``on_tick`` runs once per poll, through ``guarded_tick``: an ``Exception``
    in it is logged and the loop goes on. Give ``name`` and ``bus`` and the
    tick also says "failing", "ok" and, at a clean stop, "stopped" on
    ``_source/<name>/health``.
    """
    ev = stop if stop is not None else threading.Event()
    tick = guarded_tick(on_tick, name=name, bus=bus) if on_tick is not None else None
    stopped = False
    try:
        while True:
            stopped = bool(ev.wait(poll_s))     # `wait` is all a stop object must offer
            if stopped:
                break
            if tick is not None:
                tick()
    except KeyboardInterrupt:
        pass
    finally:
        if stopped and bus is not None and name:
            _publish_health(bus, name, {"state": "stopped", "error": None, "failures": 0})


def start_tick_thread(name: str, period_s: float, tick: Callable[[], None], *,
                      stop: threading.Event, bus: Any = None) -> threading.Thread:
    """Start a daemon thread that parks on ``stop`` and runs ``tick`` every
    ``period_s`` seconds through ``guarded_tick``. Returns the started thread."""
    t = threading.Thread(
        target=lambda: park(stop, poll_s=period_s, on_tick=tick, name=name, bus=bus),
        name=f"{name}-tick", daemon=True)
    t.start()
    return t


__all__ = [
    "GuardedTick",
    "HEALTH_NS_FORMAT",
    "guarded_tick",
    "health_ns",
    "park",
    "start_tick_thread",
]
