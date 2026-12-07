"""The Watchdog, which says when an emitter that should be there has gone offline."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone

from .collector import OUTAGE_S, Collector, is_list
from .emitter import Emitter, Outlet
from .frame import (
    AUDIENCE, NOBODY, Digest, Item, State, is_int, is_number, matches, utc_text, wrong,
)
from .store import Store


@dataclass
class _Outage:
    """The newest outage of an emitter; 0: there was none yet."""

    episode: int = 0
    open: bool = False


def _read_outage(data) -> "_Outage | None":
    """An outage as it was saved, or None when that is damaged."""
    try:
        datetime.fromtimestamp(data["episode"], timezone.utc)
        if is_int(data["episode"]) and isinstance(data["open"], bool):
            return _Outage(data["episode"], data["open"])
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        pass
    return None


class _Teller(Emitter):
    """The Watchdog's own notice: one ``now`` item for each open outage."""

    kind = "watch"

    def __init__(self, bus, watchdog: "Watchdog"):
        self.name, self.period_s, self._watchdog = watchdog.name, watchdog.period_s, watchdog
        super().__init__(bus)

    def audiences(self) -> "tuple[str, ...]":
        return tuple(self._watchdog.tell)

    def snapshot(self, audience: str) -> State:
        return self._watchdog.offline()


class Watchdog(Collector):
    """Publishes a verdict about each emitter in ``expects``, as ``watch/<emitter>``, every
    ``period_s`` seconds, and a notice of the open outages to each audience in ``tell``.

    An outage begins when an emitter is silent, after ``grace_s`` when it is stopped or
    unreadable, and after ``first_frame_s`` when it never spoke; it ends when the emitter is live.
    Act once for each ``episode`` while ``outage`` is true, since the verdict repeats.

    Time as stopped and time as unreadable add up to one ``grace_s`` when nothing is between them.
    An outage that the store can't save is published all the same; after a restart it may then
    have another ``episode``.

    The ``emitter`` of a frame is the sender's own word, not proven. A plug-in that the host
    allows notices of any kind can send ``stopping`` or ``ok`` frames under the name of one of the
    host's emitters: the first opens an outage that isn't there, the second hides one that is.
    So a Watchdog can be fooled: expect only emitters whose senders you trust, or that no
    plug-in can reach."""

    name = "watch"
    accepts = ("notice/*",)
    tell: "tuple[str, ...]" = ()
    period_s = 3.0
    grace_s = OUTAGE_S
    first_frame_s = 90.0

    def __init__(self, bus, *, store: Store):
        for field in ("grace_s", "first_frame_s"):
            if not is_number(getattr(self, field)):
                raise wrong(field, getattr(self, field), "90.0")
        if not is_list(self.tell, lambda name: matches(AUDIENCE, name) and name != NOBODY):
            raise wrong("tell", self.tell, "('operator',)")
        super().__init__(bus, store=store)
        self._teller = _Teller(bus, self)

    def _reset(self, data: dict) -> None:
        super()._reset(data)
        self._outlet, self._said_at = Outlet(self._bus), None
        self._phases: "dict[str, tuple[str, float]]" = {}  # emitter -> phase, steady time
        saved = data.get("outages")
        read = {name: _read_outage(one) for name, one in saved.items()} if isinstance(
            saved, dict) else {}
        self._outages = {name: one for name, one in read.items() if one}

    def start(self, *, worker: bool = True) -> None:
        self._teller.start(worker=False)
        super().start(worker=worker)

    def stop(self) -> None:
        super().stop()
        self._teller.stop()

    def step(self, steady: float, wall: datetime) -> int:
        """Take in what was heard, and publish the verdicts and the notice when they are due.
        Gives 0: a Watchdog offers no digest."""
        super().step(steady, wall)
        if self._run is None:
            return 0
        if self._said_at is None or steady - self._said_at >= self.period_s:
            self._said_at = steady
            for emitter in self.expects:
                self._outlet.publish(f"watch/{emitter}", self._verdict(emitter, wall))
        self._teller.step(steady, wall)
        return 0

    def offline(self) -> State:
        """The open outages as the items of a notice."""
        items = []
        with self._lock:
            for emitter in self.expects:
                outage, condition = self._outages[emitter], self._conditions[emitter]
                if outage.open:
                    since = f"{condition.since.astimezone(timezone.utc):%H:%M}Z"
                    items.append(Item(
                        f"{emitter}:{outage.episode}",
                        datetime.fromtimestamp(outage.episode, timezone.utc), "now",
                        text=f"{emitter}: {condition.state} since {since}"))
        names = [item.id.partition(":")[0] for item in items]
        who = f"{len(names)} emitters" if len(names) > 1 else "".join(names)
        return State(tuple(items), f"{who} offline" if who else "")

    def _judge(self, wall: datetime) -> None:
        super()._judge(wall)
        for emitter in self.expects:
            state = self._conditions[emitter].state
            phase = "down" if state in ("stopped", "unreadable") else state
            if phase != self._phases.get(emitter, ("", 0.0))[0]:
                self._phases[emitter] = phase, self._steady
            wait = {"silent": 0.0, "down": self.grace_s, "not-heard-yet": self.first_frame_s}
            outage = self._outages.setdefault(emitter, _Outage())
            if outage.open:
                begins, ends = False, phase == "live"
            else:
                begins, ends = phase in wait and (
                    self._steady - self._phases[emitter][1] >= wait[phase]), False
            if begins:
                outage.episode = max(int(wall.timestamp()), outage.episode + 1)
            if begins or ends:
                outage.open, self._changed = begins, True

    def _verdict(self, emitter: str, wall: datetime) -> dict:
        with self._lock:
            condition, outage = self._conditions[emitter], self._outages[emitter]
            return {"v": 1, "period_s": self.period_s, "as_of": utc_text(wall),
                    "watchdog": self.name, "emitter": emitter, "condition": condition.state,
                    "since": utc_text(condition.since), "outage": outage.open,
                    "episode": outage.episode}

    def _digests(self, wall: datetime) -> "Iterator[Digest]":
        return iter(())

    def _data(self) -> dict:
        return {**super()._data(), "outages": {
            name: {"episode": one.episode, "open": one.open}
            for name, one in self._outages.items()}}
