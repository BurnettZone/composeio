"""The Emitter, which repeats what is pending, and the worker thread of all three classes."""
from __future__ import annotations

import logging
import secrets
import threading
import time
from collections.abc import Callable, Iterable
from datetime import datetime, timezone

from .frame import (
    AUDIENCE, EARLIEST, LATEST, MAX_FRAGMENT, MAX_TEXT, NOBODY, SILENT_PERIODS, WORD, Item, State,
    cut, fit, is_number, item_order, matches, read_frame, read_items, utc_text, wrong,
)

log = logging.getLogger("compose_plugins.peers")

WAIT_S = 1.0  # `stop` waits this long for the worker, then for a publish: 2 s in all
CLOCK_LOG_S = 60.0  # a wall clock out of range is logged at most this often


class Worker:
    """A daemon thread that calls ``turn(steady, wall)``, which gives the seconds to the next."""

    def __init__(self, name: str, turn: "Callable[[float, datetime], float]"):
        self._turn, self._over, self._woken = turn, False, threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    def wake(self) -> None:
        self._woken.set()

    def stop(self) -> None:
        self._over = True
        self._woken.set()
        if threading.current_thread() is not self._thread:
            self._thread.join(WAIT_S)

    def _run(self) -> None:
        while True:
            self._woken.clear()  # before the test of `_over`, so that a stop is never missed
            if self._over:
                return
            try:
                pause = self._turn(time.monotonic(), datetime.now(timezone.utc))
            except Exception:
                log.exception("%s: a step failed; the next comes in a second",
                              self._thread.name)
                pause = 1.0
            self._woken.wait(min(pause, threading.TIMEOUT_MAX))


class Outlet:
    """Publishes frames, and declares a name before its first one and after a new period."""

    def __init__(self, bus):
        self._bus, self._declared = bus, {}

    def publish(self, name: str, value: dict) -> bool:
        """False, and a line in the log, when the bus or a subscriber raised."""
        period_s = value["period_s"]
        try:
            if self._declared.get(name) != period_s:
                self._bus.register_namespace(name, "json", refresh_interval=period_s, hold=False)
                self._declared[name] = period_s
            self._bus.publish_state(name, value)
            return True
        except Exception:
            log.exception("%s: the frame was not published", name)
            return False


class _Run:
    """What an Emitter knows between ``start`` and ``stop``."""

    def __init__(self, bus):
        self.outlet = Outlet(bus)
        self.instance = ""  # until the first step
        self.sent_at = 0.0
        self.tried = False  # a round was due once, sent or not
        self.audiences = [NOBODY]  # of the last round


class Emitter:
    """Publishes the whole state of one kind to each audience, every ``period_s`` seconds.

    Set ``name`` and ``kind`` and write ``audiences`` and ``snapshot``. ``after_s`` is the age at
    which an ``after`` item is told when the item has none of its own. Set ``validity_s``, at
    least three periods, only when the items die with their source.

    ``period_s`` may change while it runs: a ``validity_s`` that is then below three periods is
    sent as three periods, and a wrong ``period_s`` makes ``step`` raise ValueError.

    While the wall clock is outside the years 2000 to 2200, as on a board whose clock isn't set,
    it sends nothing, since every reader refuses such a frame; it logs that at most once a minute
    and counts each round not sent in ``counts()``."""

    name: str
    kind: str
    period_s = 30.0
    after_s = 900.0
    validity_s: "float | None" = None

    def __init__(self, bus):
        for field in ("name", "kind"):
            value = getattr(self, field, None)
            if not matches(WORD, value):
                raise wrong(field, value, "'mail': a to z, 0 to 9, _ and -, at most 32")
        self._check_period()
        if not is_number(self.after_s):
            raise wrong("after_s", self.after_s, "900.0")
        least = SILENT_PERIODS * self.period_s
        if self.validity_s is not None and not is_number(self.validity_s, least):
            raise wrong("validity_s", self.validity_s, f"None, or {least} (three periods) or more")
        self._bus = bus
        self._run: "_Run | None" = None
        self._worker: "Worker | None" = None
        self._sending = threading.RLock()  # held while a frame goes out, never in `snapshot`
        self._counts = {"clock-out-of-range": 0}
        self._clock_said = -float("inf")  # steady time of the last log of a wrong clock

    def audiences(self) -> "Iterable[str]":
        """Every audience served now, also one with nothing pending. A name that isn't right is
        logged and left out; when none is right, the round says ``unreadable``, as after a raise."""
        raise NotImplementedError

    def snapshot(self, audience: str) -> State:
        """All that is pending for *audience*. Raise when the source can't be read."""
        raise NotImplementedError

    def start(self, *, worker: bool = True) -> None:
        """Begin, with a thread of its own, or with ``worker=False`` for a host that calls
        ``step`` itself."""
        if self._run is not None:
            raise RuntimeError(f"the emitter {self.name!r} is started already")
        self._run = _Run(self._bus)
        if worker:
            self._worker = Worker(f"emitter-{self.name}", self._turn)

    def step(self, steady: float, wall: datetime) -> int:
        """Send a round if one is due; gives the number of frames sent. *steady* is a clock in
        seconds that only goes forward, *wall* the time with its zone."""
        run = self._run
        self._check_period()
        if run is None or (run.tried and steady - run.sent_at < self.period_s):
            return 0
        right = self._clock_right(wall, steady)
        as_of = utc_text(wall) if right else ""  # a wall without a zone raises here
        run.tried, run.sent_at = True, steady
        if not right:
            return 0
        run.instance = run.instance or f"{as_of}-{secrets.token_hex(4)}"
        readable = self._find_audiences(run)
        sent = 0
        for audience in list(run.audiences):
            value = self._read(run, audience, as_of, readable)
            with self._sending:
                if self._run is not run:  # stopped in the meantime: nothing after the goodbye
                    break
                sent += run.outlet.publish(f"notice/{audience}/{self.kind}", value)
        return sent

    def stop(self, wall: "datetime | None" = None) -> None:
        """End with a ``stopping`` frame to each audience of the last round. Before the first
        step there is nothing to end, and nothing is sent."""
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.stop()
        free = self._sending.acquire(timeout=WAIT_S)
        try:
            run, self._run = self._run, None
            if run is None or not run.instance:
                return  # nobody has heard of it
            if not free:
                log.error("emitter %s: a publish hangs, so no goodbye is sent", self.name)
                return
            wall = wall or datetime.now(timezone.utc)
            if not self._clock_right(wall, time.monotonic()):
                return
            as_of = utc_text(wall)
            for audience in run.audiences:
                run.outlet.publish(f"notice/{audience}/{self.kind}",
                                   self._frame(run, audience, as_of, "stopping"))
        finally:
            if free:
                self._sending.release()

    def counts(self) -> "dict[str, int]":
        """``clock-out-of-range``: the rounds, and goodbyes, not sent for a wrong wall clock."""
        return dict(self._counts)

    def _clock_right(self, wall: datetime, steady: float) -> bool:
        """Whether *wall* is in the range of a frame's times; else count it, and log it at most
        once a minute."""
        if wall.utcoffset() is None or EARLIEST <= wall <= LATEST:
            return True
        self._counts["clock-out-of-range"] += 1
        if steady - self._clock_said >= CLOCK_LOG_S:
            self._clock_said = steady
            log.error("emitter %s: the wall clock reads %s, outside 2000 to 2200: nothing is "
                      "sent until it is set", self.name, wall.isoformat())
        return False

    def _turn(self, steady: float, wall: datetime) -> float:
        self.step(steady, wall)
        run = self._run
        due = self.period_s - (time.monotonic() - run.sent_at) if run else 0.0
        return max(0.0, min(1.0, due))

    def _check_period(self) -> None:
        if not (is_number(self.period_s) and self.period_s > 0):
            raise wrong("period_s", self.period_s, "30.0")

    def _find_audiences(self, run: _Run) -> bool:
        """Set the audiences of this round; False when they can't be read."""
        try:
            found = self.audiences()
            if isinstance(found, str):
                raise TypeError(f"audiences() gave the text {found!r}, not a list of names")
            found = list(dict.fromkeys(found))
        except Exception:
            log.exception("emitter %s: its audiences can't be read", self.name)
            return False
        right = [name for name in found if matches(AUDIENCE, name) and name != NOBODY]
        if len(right) < len(found):
            log.error("emitter %s: not all of these are names of audiences: %r", self.name, found)
        if found and not right:
            return False
        run.audiences = right or [NOBODY]
        return True

    def _read(self, run: _Run, audience: str, as_of: str, readable: bool) -> dict:
        """The frame for *audience*, which is ``unreadable`` when its state can't be read."""
        if readable and audience != NOBODY:
            try:
                state = self.snapshot(audience)
                items = sorted((self._item(item) for item in state.items), key=item_order)
                read_items(items)  # all of them, also those that the cut takes away
                value = self._frame(run, audience, as_of, "ok")
                value.update(fragment=fit(state.fragment, MAX_FRAGMENT), total=len(items),
                             items=cut(items))
                read_frame(f"notice/{audience}/{self.kind}", value)
                return value
            except Exception:
                log.exception("emitter %s: no right state for %s", self.name, audience)
                readable = False
        return self._frame(run, audience, as_of, "ok" if readable else "unreadable")

    def _item(self, item: Item) -> dict:
        made = {"id": item.id, "since": utc_text(item.since), "when": item.when,
                "text": fit(item.text, MAX_TEXT)}
        if item.when == "after" or item.after_s is not None:  # elsewhere it breaks the frame
            made["after_s"] = self.after_s if item.after_s is None else item.after_s
        return made

    def _frame(self, run: _Run, audience: str, as_of: str, status: str) -> dict:
        """A new frame without content."""
        made = {"v": 1, "emitter": self.name, "instance": run.instance, "audience": audience,
                "kind": self.kind, "period_s": self.period_s, "status": status, "as_of": as_of,
                "fragment": "", "total": 0, "items": []}
        if self.validity_s is not None:  # the period may have grown since it was set
            made["validity_s"] = max(self.validity_s, SILENT_PERIODS * self.period_s)
        return made
