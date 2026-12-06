"""The Collector, which takes in the frames it lists, holds their items and tells each once."""
from __future__ import annotations

import math
import secrets
import threading
from collections import OrderedDict, deque
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from types import MappingProxyType

from composebus.transport import MessageType

from .emitter import Worker, log
from .frame import (
    SILENT_PERIODS, WHENS, WORD, Condition, Digest, Frame, Item, Part, View, is_int,
    is_newer_version, is_number, is_too_big, matches, read_frame, wrong,
)
from .store import Marks, Store

AWAY_TICKS = 5  # steps further apart than this many ticks: the Collector was away
COUNTS = ("accepted", "not-listed", "not-state", "bad-frame", "newer-version", "older-instance",
          "too-many-names", "too-many-emitters", "clamped", "names-dropped", "inbox-dropped",
          "marks-dropped", "emitters-evicted")
OUTAGE_S = 300.0  # the outage timeout, as the default ``grace_s`` of a Watchdog
QUIET_NAME_S = 86400.0  # a name without items is forgotten after a day without a frame
TICKETS_PER_AUDIENCE = 8  # open tickets of one audience; with as many, it gets no new digest
INBOX_PER_NAME = 4  # frames of one name that wait for a step, the last heard; older ones go
#: frames that wait for a step in all are at most this many times ``names_limit`` (4,000); above
#: it the oldest heard goes
INBOX_PER_NAMES_LIMIT = 4
#: digests offered by one step; the audiences beyond them come first at the next. Each answer
#: saves the marks, so this keeps a step's work in proportion to what is held, not its square
DIGESTS_PER_STEP = 32


def _nothing(*_) -> None:
    """Listens to nothing: it only makes the transports fetch a name."""


def _listed(entry: str, name: str) -> bool:
    """Whether an entry of ``accepts`` takes *name*; ``a/*`` takes all below ``a/``, not ``a``."""
    return entry in ("*", name) or (entry.endswith("/*") and name.startswith(entry[:-1]))


def _is_entry(entry) -> bool:
    if not isinstance(entry, str) or not entry:
        return False
    return entry == "*" or "*" not in (entry[:-2] if entry.endswith("/*") else entry)


def _read(name: str, value: object) -> "tuple[str, Frame | None]":
    """The word under which a frame counts, and the frame when it is right. The work is bounded:
    a frame is looked at up to its 256 KiB, however large."""
    if is_newer_version(value):
        return "newer-version", None
    try:
        if is_too_big(value):
            return "bad-frame", None
        return "accepted", read_frame(name, value)
    except Exception:  # whatever a stranger's value does, it is a bad frame
        return "bad-frame", None


def is_list(value, right) -> bool:
    """Whether a setting is a list of right values; one text is not a list of its letters."""
    return isinstance(value, (tuple, list, set, frozenset)) and all(right(one) for one in value)


@dataclass
class _Held:
    """What is known under one name: its newest frame, and the last ``ok`` one until its end."""

    newest: Frame
    heard: float  # steady time
    heard_on: date
    ok: "Frame | None" = None
    ok_heard: float = 0.0

    def is_old(self, steady: float) -> bool:
        return steady - self.heard >= SILENT_PERIODS * self.newest.period_s

    @property
    def items(self) -> "tuple[Item, ...]":
        return self.ok.items if self.ok else ()


@dataclass
class _Ticket:
    """A digest without an answer, its audience, and what it tells: name -> ``{id: when}``."""

    at: float  # steady time
    audience: str = ""
    tells: "dict[str, dict[str, str]]" = field(default_factory=dict)


def _is_due(item: Item, wall: datetime) -> bool:
    if item.when == "after":
        return max(0.0, (wall - item.since).total_seconds()) >= item.after_s
    return item.when == "now"


class Collector:
    """Hears the notices in ``accepts`` and passes on what is due, once, to ``deliver``.

    ``accepts`` holds names, patterns such as ``notice/agent-a/*``, or ``*``. ``expects`` names
    the emitters whose silence from the start is worth knowing. ``summary_above`` gives, for a
    kind, the number of items above which one line stands for them all.

    What a sender makes is held within limits, each counted in ``counts()`` when it is hit.
    ``names_limit`` is the number of names it holds at most, and ``emitters_limit`` the number
    of emitters, not counting those in ``expects``. A frame under a new name above the limit, if
    nothing else refuses it, takes the place of the silent name (three of its periods without a
    frame) that has been quiet longest, which is forgotten with its items (``names-dropped``);
    if no name is silent, it is refused (``too-many-names``). A frame of a new emitter above its
    limit, if nothing else refuses it, takes the place of the emitter that has been silent
    longest past its forgetting time (three of its clamped periods and 300 s), which is
    forgotten with its names and their items (``emitters-evicted``); if none is that silent, the
    frame is refused (``too-many-emitters``); an emitter in ``expects`` is never forgotten for
    another. A name without items that has had no frame for a day is forgotten, and an emitter
    not in ``expects`` that holds no item, once its last frame is three of its periods and the
    outage timeout (300 s) old, with its condition. A frame larger than 256 KiB, or with a text
    over its limit in characters (``instance`` 33, ``emitter`` and ``kind`` 32, ``audience`` 64,
    the name 104, ``fragment`` 40, an item's ``id`` 128 and ``text`` 60, ``as_of`` and ``since``
    24), is a ``bad-frame``, counted at once, and nothing of it is kept or used as a key. A
    sender's numbers are clamped (``clamped``): ``period_s`` into 0.5 s to an hour,
    ``validity_s`` and ``after_s`` to 30 days, ``total`` to a million; so whatever a sender
    says, an emitter without items that it doesn't renew is gone within three hours and five
    minutes (one period more after an absence), and a name without items within a day. At most
    four frames of one name, and four times ``names_limit`` in all, wait for a step; above them
    the oldest heard goes (``inbox-dropped``). An audience with eight open tickets gets no new
    digest until one closes, and a step offers at most 32 digests: the other audiences come
    first at the next step. Marks are at most 200 for a name and 20,000 in all
    (``marks-dropped``). A step costs time in proportion to what is held.

    The ``emitter`` of a frame is the sender's own word, not proven: any code that may send a
    notice of any kind can name another's emitter, so this class can't tell two senders that
    use one name apart, and a Watchdog of the host's own emitters can be fooled by a plug-in that
    is allowed notices of any kind."""

    accepts: "tuple[str, ...]" = ()
    expects: "tuple[str, ...]" = ()
    summary_above: "Mapping[str, int]" = MappingProxyType({})
    tick_s = 1.0
    ticket_s = 60.0
    names_limit = 1000
    emitters_limit = 1000

    def __init__(self, bus, *, store: Store):
        if not is_list(self.accepts, _is_entry):
            raise wrong("accepts", self.accepts, "('notice/agent-a/*', 'notice/operator/mail')")
        if not is_list(self.expects, lambda name: matches(WORD, name)):
            raise wrong("expects", self.expects, "('mail', 'disk')")
        if not (isinstance(self.summary_above, Mapping) and all(
                matches(WORD, kind) and is_int(number) and number >= 0
                for kind, number in self.summary_above.items())):
            raise wrong("summary_above", self.summary_above, "{'dsd': 3}")
        if not (is_number(self.tick_s) and self.tick_s > 0):
            raise wrong("tick_s", self.tick_s, "1.0")
        if not is_number(self.ticket_s):
            raise wrong("ticket_s", self.ticket_s, "60.0")
        for limit in ("names_limit", "emitters_limit"):
            if not (is_int(getattr(self, limit)) and getattr(self, limit) >= 1):
                raise wrong(limit, getattr(self, limit), "1000")
        self._bus, self._store = bus, store
        self._run: "object | None" = None  # a new one at each start
        self._worker: "Worker | None" = None
        self._inbox_lock = threading.Lock()  # for the sender's thread; held for moments only
        self._lock = threading.RLock()  # for all else; never held in `deliver`
        self._reset({})

    def _reset(self, data: dict) -> None:
        """Know only what the store gave."""
        self._inbox: "OrderedDict[tuple, tuple]" = OrderedDict()  # (name, instance) -> _read
        self._inbox_keys: "dict[str, deque]" = {}  # name -> its keys in the inbox, oldest first
        self._new: "set[str]" = set()  # names in the inbox that aren't held yet
        self._room = self.names_limit  # new names that may come in before the next step
        self._counts = dict.fromkeys(COUNTS, 0)
        self._held: "dict[str, _Held]" = {}
        self._order: "OrderedDict[str, None]" = OrderedDict()  # held names, the longest quiet first
        self._quiet: "deque | None" = None  # silent held names, the longest quiet first
        self._stale: "deque | None" = None  # emitters silent past their time, longest first
        self._evicted: "set[str]" = set()  # emitters forgotten for new ones in this step
        self._last: "dict[str, _Held]" = {}  # emitter -> its last frame under any name
        self._conditions: "dict[str, Condition]" = {}
        self._shown: "Mapping[str, Condition]" = MappingProxyType({})  # as of the last step
        self._tickets: "dict[str, _Ticket]" = {}
        self._open: "dict[str, dict[str, _Ticket]]" = {}  # audience -> its open tickets
        self._after: "str | None" = None  # the audience after which the next step goes on
        self._steady, self._back = math.inf, -math.inf  # the last step; the last return
        self._marks = Marks(data.get("marks"))
        self._changed = False  # something to save beside the marks
        self._store_failed = False

    def deliver(self, digest: Digest) -> bool:
        """Pass *digest* on, quickly: one worker serves all audiences. True: it was taken, and
        ``confirmed``, ``failed`` or ``held`` follows, or was called in here already: the ticket is
        open. False: not now, offer it again.

        After a raise, or an answer that is no bool, what this digest tells waits ``ticket_s``;
        new items don't. An item that closes before the answer is told again if it comes back."""
        raise NotImplementedError

    def start(self, *, worker: bool = True) -> None:
        """Begin, with a thread of its own, or with ``worker=False`` for a host that calls
        ``step`` itself."""
        if self._run is not None:
            raise RuntimeError("this collector is started already")
        try:
            data = self._store.load()
        except Exception:
            log.exception("the store can't be read: what was told before may be told again")
            data = {}
        with self._lock:
            self._reset(data)
            self._run = object()
        if worker:
            self._worker = Worker("collector", self._turn)
        self._bus.on_message(self._hear)
        for entry in self.accepts:
            self._bus.subscribe_pattern(entry, _nothing)

    def stop(self) -> None:
        """End. Open tickets are closed, so their items are told after the next start. The bus
        keeps an empty function for each exact name in ``accepts``: it can't take one back."""
        worker, self._worker, self._run = self._worker, None, None
        self._bus.off_message(self._hear)
        for entry in self.accepts:
            self._bus.unsubscribe_pattern(entry, _nothing)
        if worker is not None:
            worker.stop()

    def _turn(self, steady: float, wall: datetime) -> float:
        self.step(steady, wall)
        return self.tick_s

    # -- in the sender's thread ------------------------------------------------------------- #
    def _hear(self, message) -> None:
        name, value = message.namespace, message.value
        listed = any(_listed(entry, name) for entry in self.accepts)
        if not listed or message.type is not MessageType.STATE:
            with self._inbox_lock:
                self._counts["not-state" if listed else "not-listed"] += 1
            return
        read = _read(name, value)
        if read[1] is None:        # a frame that is no right one is counted, and nothing of it kept
            with self._inbox_lock:
                self._counts[read[0]] += 1
            return
        key = name, read[1].instance
        with self._inbox_lock:
            if name not in self._held and name not in self._new:
                if len(self._new) >= self._room:
                    self._counts["too-many-names"] += 1
                    return
                self._new.add(name)
            self._keep(key, read)
        worker = self._worker
        if worker is not None:
            worker.wake()

    def _keep(self, key: tuple, read: tuple) -> None:
        """Keep a frame for the next step, in the order of arrival, within the inbox's limits."""
        keys = self._inbox_keys.setdefault(key[0], deque())
        if key in self._inbox:
            keys.remove(key)
            self._inbox.move_to_end(key)
        keys.append(key)
        self._inbox[key] = read
        if len(keys) > INBOX_PER_NAME:
            del self._inbox[keys.popleft()]
            self._counts["inbox-dropped"] += 1
        if len(self._inbox) > INBOX_PER_NAMES_LIMIT * self.names_limit:
            (name, _), _ = self._inbox.popitem(last=False)
            self._inbox_keys[name].popleft()  # the oldest of all is the oldest of its name
            self._counts["inbox-dropped"] += 1

    # -- answers and questions, from any thread --------------------------------------------- #
    def confirmed(self, ticket: str) -> bool:
        """The receiver has it: its items are told. False when the ticket isn't open."""
        with self._lock:
            found = self._close(ticket)
            if found is None:
                return False
            for name, told in found.tells.items():
                if name in self._held:           # a name forgotten meanwhile held nothing
                    self._marks.add(name, self._held[name].heard_on, told)
            self._save()
            return True

    def failed(self, ticket: str) -> bool:
        """The receiver didn't get it: the next step offers it again."""
        with self._lock:
            return self._close(ticket) is not None

    def held(self, ticket: str) -> bool:
        """It still stands at the receiver, unread: wait ``ticket_s`` again."""
        with self._lock:
            found = self._tickets.get(ticket) if self._run is not None else None
            if found is not None:
                found.at = self._steady
            return found is not None

    def _close(self, ticket: str) -> "_Ticket | None":
        found = self._tickets.pop(ticket, None) if self._run is not None else None
        mine = self._open.get(found.audience, {}) if found is not None else {}
        mine.pop(ticket, None)
        if found is not None and not mine:
            self._open.pop(found.audience, None)
        return found

    def counts(self) -> "dict[str, int]":
        """How many frames were accepted, and how many refused for each reason; how many were
        clamped, and what was dropped for a limit."""
        with self._inbox_lock:
            return {**self._counts, "marks-dropped": self._marks.dropped}

    def view(self, audience: str) -> View:
        """All that is open for *audience*, told or not, as of the last step."""
        with self._lock:
            names = [name for name, held in self._held.items()
                     if held.newest.audience == audience and held.items]
            parts = tuple(self._part(name, self._held[name].items)
                          for name in self._in_order(names))
            return View(audience, parts, self._shown)

    # -- a step ----------------------------------------------------------------------------- #
    def step(self, steady: float, wall: datetime) -> int:
        """Take in what was heard and offer what is due; gives the number of digests offered.
        *steady* is a clock in seconds that only goes forward, *wall* the time with its zone.

        After a pause of more than five ``tick_s`` an emitter keeps its last condition until it
        speaks, or for one of its periods."""
        with self._lock:
            run = self._run
            if run is None:
                return 0
            if steady - self._steady > AWAY_TICKS * self.tick_s:
                self._back = steady
            self._steady, self._quiet, self._stale = steady, None, None
            self._marks.forget(wall.date(), {
                name: {item.id for item in held.items} for name, held in self._held.items()})
            self._take_in(wall)
            self._forget()
            self._judge(wall)
            self._expire()
            digests = list(self._digests(wall))
            if self._marks.changed or self._changed:
                self._save()
        offered = 0
        for digest in digests:
            if self._run is not run:
                break
            self._offer(digest)
            offered += 1
        return offered

    def _take_in(self, wall: datetime) -> None:
        with self._inbox_lock:
            inbox, self._inbox, self._new = self._inbox, OrderedDict(), set()
            self._inbox_keys = {}
        for (name, _), read in inbox.items():
            result = self._take(name, read, wall)
            clamped = result == "accepted" and read[1].clamped
            with self._inbox_lock:
                self._counts[result] += 1
                self._counts["clamped"] += clamped
        if self._evicted:
            for name, held in list(self._held.items()):
                if {held.newest.emitter, held.ok.emitter if held.ok else None} & self._evicted:
                    self._drop_name(name)
            self._evicted = set()
        for held in self._held.values():
            if held.ok and held.ok.validity_s is not None and not self._is_waiting(held) and (
                    self._steady - held.ok_heard >= held.ok.validity_s):
                held.ok = None

    def _take(self, name: str, read: tuple, wall: datetime) -> str:
        """Hold a frame, as ``_read`` found it; gives the word under which it counts."""
        word, frame = read
        if frame is None:
            return word
        before = self._held.get(name)
        if before and frame.instance < before.newest.instance and (
                before.newest.status != "stopping" and not before.is_old(self._steady)):
            return "older-instance"
        crowded = frame.emitter not in self._last and frame.emitter not in self.expects and (
            len(self._last) >= self.emitters_limit)
        stale = self._stale_emitter() if crowded else None
        if crowded and stale is None:
            return "too-many-emitters"
        if before is None and len(self._held) >= self.names_limit and not self._make_room():
            return "too-many-names"  # only a frame that is otherwise taken makes room
        if stale is not None:   # and so a frame that is otherwise taken makes room for its emitter
            self._evict(stale)
        self._evicted.discard(frame.emitter)  # one that speaks again in this step stays
        now = _Held(frame, self._steady, wall.date())
        if frame.status == "ok":
            now.ok, now.ok_heard = frame, self._steady
        elif before:
            now.ok, now.ok_heard = before.ok, before.ok_heard
        self._held[name] = self._last[frame.emitter] = now
        self._order[name] = None
        self._order.move_to_end(name)
        self._reopen(name, frame, wall)
        return "accepted"

    def _make_room(self) -> bool:
        """Forget the silent held name that has been quiet longest, for a new one; the
        silent names are found once a step, and a name that spoke since is passed over."""
        if self._quiet is None:
            self._quiet = deque(name for name in self._order if self._is_silent(self._held[name]))
        while self._quiet:
            name = self._quiet.popleft()
            if name in self._held and self._is_silent(self._held[name]):
                self._drop_name(name)
                with self._inbox_lock:
                    self._counts["names-dropped"] += 1
                return True
        return False

    def _stale_emitter(self) -> "str | None":
        """The emitter that has been silent longest past its forgetting time (three of its
        clamped periods and the outage timeout), not one in ``expects``; None when there is none.
        The candidates are found once a step, longest silent first."""
        if self._stale is None:
            self._stale = deque(emitter for emitter, last in sorted(
                self._last.items(), key=lambda one: one[1].heard) if self._is_stale(emitter, last))
        while self._stale:
            emitter = self._stale[0]
            if emitter in self._last and self._is_stale(emitter, self._last[emitter]):
                return emitter
            self._stale.popleft()  # it spoke since, or went already
        return None

    def _is_stale(self, emitter: str, last: _Held) -> bool:
        return emitter not in self.expects and not self._is_waiting(last) and (
            self._steady - last.heard >= SILENT_PERIODS * last.newest.period_s + OUTAGE_S)

    def _evict(self, emitter: str) -> None:
        """Forget *emitter* and its condition for a new one; its names go at the end of the
        step (``_take_in``), with their items."""
        del self._last[emitter]
        self._conditions.pop(emitter, None)
        self._stale.popleft()
        self._evicted.add(emitter)
        with self._inbox_lock:
            self._counts["emitters-evicted"] += 1

    def _is_silent(self, held: _Held) -> bool:
        return held.is_old(self._steady) and not self._is_waiting(held)

    def _drop_name(self, name: str) -> None:
        del self._held[name], self._order[name]

    def _reopen(self, name: str, frame: Frame, wall: datetime) -> None:
        """Forget that an item was told, or is being told, when a whole list is without it."""
        here = {item.id for item in frame.items}
        whole = frame.status == "ok" and frame.total == len(here)
        self._marks.heard(name, wall.date(), here, whole)
        if whole:
            for ticket in self._open.get(frame.audience, {}).values():
                told = ticket.tells.get(name, {})
                ticket.tells[name] = {key: when for key, when in told.items() if key in here}

    def _is_waiting(self, held: _Held) -> bool:
        """Just back, the Collector gives an emitter one period to speak before it judges."""
        last = self._last.get(held.newest.emitter, held)
        return self._steady < self._back + last.newest.period_s

    def _forget(self) -> None:
        """Forget a name without items that has had no frame for a day, and an emitter not in
        ``expects`` that holds no item, once its last frame is three of its periods and the
        outage timeout old, with its condition. Not while the Collector is just back."""
        holding, silent = set(self.expects), 0
        for name, held in list(self._held.items()):
            if held.items:
                holding.update((held.newest.emitter, held.ok.emitter))
            elif self._steady - held.heard >= QUIET_NAME_S and not self._is_waiting(held):
                self._drop_name(name)
                continue
            silent += self._is_silent(held)
        with self._inbox_lock:
            self._room = self.names_limit - len(self._held) + silent
        for emitter, last in list(self._last.items()):
            quiet = SILENT_PERIODS * last.newest.period_s + OUTAGE_S
            if emitter not in holding and self._steady - last.heard >= quiet and (
                    not self._is_waiting(last)):
                del self._last[emitter]
                self._conditions.pop(emitter, None)

    def _judge(self, wall: datetime) -> None:
        """Find the condition of each emitter."""
        unreadable = {held.newest.emitter for held in self._held.values()
                      if held.newest.status == "unreadable" and not held.is_old(self._steady)}
        for emitter in dict.fromkeys((*self.expects, *self._last)):
            state = self._state(emitter, emitter in unreadable)
            before = self._conditions.get(emitter)
            if before is None or before.state != state:
                self._conditions[emitter] = Condition(state, wall)
        self._shown = MappingProxyType(dict(self._conditions))  # one for all digests of a step

    def _state(self, emitter: str, unreadable: bool) -> str:
        last = self._last.get(emitter)
        if last is None:
            return "not-heard-yet"
        if last.newest.status == "stopping":
            return "stopped"
        if last.is_old(self._steady):
            return self._conditions[emitter].state if self._is_waiting(last) else "silent"
        return "unreadable" if unreadable else "live"

    def _expire(self) -> None:
        """Close the tickets that waited ``ticket_s``, and index the rest by audience."""
        self._tickets = {key: ticket for key, ticket in self._tickets.items()
                         if self._steady - ticket.at < self.ticket_s}
        self._open = {}
        for key, ticket in self._tickets.items():
            self._open.setdefault(ticket.audience, {})[key] = ticket

    # -- what is told ----------------------------------------------------------------------- #
    def _digests(self, wall: datetime) -> "Iterator[Digest]":
        """One digest, with its ticket open, for each audience that has untold due items and
        fewer than ``TICKETS_PER_AUDIENCE`` open tickets; at most ``DIGESTS_PER_STEP`` of them,
        and then the next step goes on after the last audience served, so each has its turn."""
        audiences = list(self._names_by_audience().items())
        start = next((n + 1 for n, (one, _) in enumerate(audiences) if one == self._after), 0)
        offered, self._after = 0, None
        for audience, names in audiences[start:] + audiences[:start]:
            digest = self._digest(audience, names, wall)
            if digest is None:
                continue
            yield digest
            offered += 1
            if offered >= DIGESTS_PER_STEP:
                self._after = audience
                return

    def _digest(self, audience: str, names: "list[str]", wall: datetime) -> "Digest | None":
        mine = self._open.get(audience, {})
        if len(mine) >= TICKETS_PER_AUDIENCE:
            return None
        names, tickets = self._in_order(names), tuple(mine.values())
        untold = {name: [item for item in self._held[name].items
                         if self._is_untold(name, item, tickets)] for name in names}
        tells = {name: self._telling(items, wall) for name, items in untold.items()}
        if not any(tells.values()):
            return None
        parts = []
        for name in names:
            rides = [item for item in self._held[name].items if item.when == "ride"]
            if untold[name] or rides:
                parts.append(self._part(name, (*tells[name], *rides)))
        ticket = secrets.token_hex(8)
        self._tickets[ticket] = self._open.setdefault(audience, {})[ticket] = _Ticket(
            self._steady, audience, {name: {item.id: item.when for item in items}
                                     for name, items in tells.items()})
        return Digest(
            audience, tuple(parts), self._shown, ticket,
            MappingProxyType({self._held[name].newest.kind: tuple(item.id for item in items)
                              for name, items in tells.items() if items}))

    def _is_untold(self, name: str, item: Item, tickets: "tuple[_Ticket, ...]") -> bool:
        """Not told, nor under an open ticket of its audience (*tickets*); or only before it
        became urgent."""
        if item.when == "ride":
            return False
        told = {self._marks.get(name, item.id)} | {
            ticket.tells.get(name, {}).get(item.id) for ticket in tickets}
        return "now" not in told if item.when == "now" else told == {None}

    @staticmethod
    def _telling(untold: "list[Item]", wall: datetime) -> "list[Item]":
        """Each ``now`` item, and every ``after`` item as soon as one of them is due."""
        due = {item.when for item in untold if _is_due(item, wall)}
        return [item for item in untold if item.when in due]

    def _names_by_audience(self) -> "dict[str, list[str]]":
        """For each audience, in the order it was first heard, the names that hold items for it;
        in one pass over the names."""
        out: "dict[str, list[str]]" = {}
        for name, held in self._held.items():
            names = out.setdefault(held.newest.audience, [])
            if held.items:
                names.append(name)
        return out

    def _in_order(self, names: "list[str]") -> "list[str]":
        """*names* that hold items: first those with a ``now`` item, then those with ``after``,
        then the rest; in each the one with the oldest item, then by kind."""
        def place(name: str) -> tuple:
            items = self._held[name].items
            return (min(WHENS.index(item.when) for item in items),
                    min(item.since for item in items), name)
        return sorted(names, key=place)

    def _part(self, name: str, items: "tuple[Item, ...]") -> Part:
        held = self._held[name]
        frame, summary = held.ok, None
        if frame.total > self.summary_above.get(frame.kind, math.inf):
            summary, items = frame.fragment, tuple(item for item in items if item.when == "now")
        fresh = held.newest.status == "ok" and not held.is_old(self._steady)
        return Part(frame.kind, frame.emitter, frame.fragment, tuple(items), summary,
                    None if fresh else frame.as_of, frame.total)

    def _offer(self, digest: Digest) -> None:
        """Call ``deliver``. Unless it says False, the ticket stays open, also when it raises."""
        try:
            taken = self.deliver(digest)
            if not isinstance(taken, bool):
                raise TypeError(f"deliver gave {taken!r}, not True or False")
        except Exception:
            log.exception("deliver failed for %s; the next try is in %s s", digest.audience,
                          self.ticket_s)
            return
        if not taken:
            self.failed(digest.ticket)

    # -- the store -------------------------------------------------------------------------- #
    def _data(self) -> dict:
        return {"marks": self._marks.to_json()}

    def _save(self) -> None:
        """Save all; after a failure the next step tries again, and only the first is logged."""
        try:
            self._store.save(self._data())
            self._marks.changed = self._changed = self._store_failed = False
        except Exception:
            if not self._store_failed:
                log.exception("the store can't be written; each step tries again")
            self._store_failed = True
