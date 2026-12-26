"""Running a plug-in: in-process, or through the SUBPROCESS RUNNER
([CXC-PC-SUBPROCESS-RUNNER], [CXC-PC-RUNNER-LOCAL-ONLY]).

THE LINK. The host creates an ``AF_UNIX`` ``socketpair()``; the child inherits
one end (``pass_fds``). Nothing listens and no path exists. If
``socket.socketpair()`` does not yield ``AF_UNIX`` the runner REFUSES TO START
and never falls back to TCP.

FRAMES. Newline-delimited JSON. A BUS frame is ``BusMessage.to_json()``. A
CONTROL frame has a top-level ``_ctl``: host to child ``configure``, ``start``,
``stop``; child to host ``health`` (``state: running``) and ``degraded``
(``reason``). Any other ``_ctl`` value, or a line that is not one JSON object,
is refused loudly: the plug-in becomes ``failed(protocol: ...)`` and the child
is killed.

THE BOUNDARY. Only bus frames for the manifest's declared publishes
``(namespace, TYPE)`` and (0.6) notices of a declared kind are applied to the host
bus; anything else is dropped, counted and logged, at most once a minute for each
name. Only the declared subscribes and notices reach the child.

THE HOST NEVER WAITS (0.6). A publisher only puts its line into the plug-in's queue;
a writer thread for each plug-in writes it. In a queue that is full, by ``queue_limit``
messages or ``queue_bytes`` bytes, the newest STATE of each name stays, and new events are
dropped and counted. When the link takes no byte for ``write_timeout_s``, the plug-in is
ended and ``failed``. A line from the child longer than ``LINE_MAX`` ends it too.

THE WEIGHT OF A MESSAGE (0.6). A line counts bytes, memory is paid in decoded objects (a line of
256 KiB that is a list of ``{}`` is held as 6 MiB), so a message of the child that the host would
keep or publish has one budget in that unit: ``MESSAGE_WEIGHT_MAX`` (64 KiB, ``weight.py``).
It is checked twice and each refusal is counted in ``publishes_refused``, in the run's
``heavy`` (``prescan``, ``exact``) and logged once a minute: on the raw line before the parse
(a count of four bytes, no parse for a line that is over budget by it; and a scan for a run of
more than 32 digits, which Python takes a quadratic time to parse, counted as a ``prescan``
too), and exactly on what the parse made, before anything is kept or published. The host bus's log (1,000 messages)
holds at most that many times the budget. ``LINE_MAX`` is the plug-in contract's and stays.

THE LIMITS OF A NOTICE (0.6). Of one kind a plug-in reaches at most ``audiences_limit``
audiences in a run; a notice to another one is refused and counted. A notice line over
``NOTICE_MAX`` bytes is refused as a bad frame and counted. A refused name is kept and logged
cut to ``NAME_SHOWN`` characters.

CRASHES. EOF from the child, a non-zero exit, a signal, or no start handshake
within ``start_timeout`` is ``failed(<reason>)`` naming the exit code or
signal. The reader is a daemon thread that catches everything, so the host's
own loop never dies with the child.

THE UI PORT ([CXC-PC-V05-UI-PROCESS]). A plug-in that declares ``ui`` is served
from its OWN runner process. The host assigns the port; the runner is launched with
the manifest's ``port_arg`` tokens appended (every ``{port}`` replaced by the
decimal port); the child recovers the port by matching those tokens against the
``port_arg`` template, sets the instance attribute ``ui_port`` (an ``int``) BEFORE
the plug-in's ``start`` and fails the start naming "ui port not recovered" when
they do not match. At the in-process level ``ui_port`` is ``None`` and nothing is
served. The library never opens, connects to or checks that port.

Health ([CXC-PC-LIFECYCLE-HEALTH], r15): a plug-in MAY define
``health_reason(self) -> str | None``; non-None means ``degraded(<reason>)``.
In-process the host polls it after start and on each tick; in the child, the
child polls it and sends ``_ctl: degraded`` / ``_ctl: health``.
"""
from __future__ import annotations

import json
import logging
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, ClassVar, Iterable, Iterator

from composebus.transport import BusMessage, MessageType, Transport

from .errors import PluginContractRefusal
from .kernel_calls import kernel_call
from .manifest import is_notice, notice_covers
from .weight import DIGITS_MAX, MESSAGE_WEIGHT_MAX, has_long_digit_run, is_too_heavy, too_heavy_unparsed

logger = logging.getLogger(__name__)

CTL_TO_CHILD = ("configure", "start", "stop")
CTL_TO_HOST = ("health", "degraded")
CTL_VALUES = CTL_TO_CHILD + CTL_TO_HOST
HOST_SOURCE = "_host"
#: the bytes that may wait for one plug-in, and the longest line from its child
QUEUE_BYTES = 64 * 1024 * 1024
LINE_MAX = 16 * 1024 * 1024
AUDIENCES_LIMIT = 64
#: (0.6) the longest notice line from a child (a right frame is under 8 kB), and how much of
#: a refused name is kept and logged
NOTICE_MAX = 256 * 1024
NAME_SHOWN = 200
#: (0.6) the longest status, a reason in the plug-in's own words included, and the most of the
#: child's error output that is read when it ends
STATUS_SHOWN = 1000
LAST_WORDS = 64 * 1024


class RunnerRefused(PluginContractRefusal):
    """The runner refuses to start (for example: no AF_UNIX socketpair)."""


def make_socketpair() -> "tuple[socket.socket, socket.socket]":
    """The host's end and the child's end, AF_UNIX or a refusal."""
    a, b = socket.socketpair()
    if a.family != socket.AF_UNIX or b.family != socket.AF_UNIX:
        fam = a.family
        a.close()
        b.close()
        raise RunnerRefused(f"subprocess runner REFUSES TO START: socket.socketpair() "
                            f"gave {fam!r}, not AF_UNIX; it never falls back to TCP "
                            "([CXC-PC-RUNNER-LOCAL-ONLY])")
    return a, b


def frame_from_message(msg: BusMessage) -> bytes:
    return (json.dumps(msg.to_json(), separators=(",", ":")) + "\n").encode("utf-8")


def ctl_frame(value: str, **payload: Any) -> bytes:
    if value not in CTL_VALUES:
        raise RunnerRefused(f"_ctl {value!r} is not one of {list(CTL_VALUES)}")
    return (json.dumps({"_ctl": value, **payload}, separators=(",", ":")) + "\n").encode()


PLUGIN_SOURCE_PREFIX = "plugin:"


class PluginTransport(Transport):
    """The entry through which one plug-in's child frames reach the host bus
    (composebus 0.1.6, [REQ-BUS-PUBLISH-ENTRY]).

    It carries nothing itself: the host puts each child frame on its bus with
    ``bus.publish_entry(frame, transport_id)``, which runs the full local publish
    path and stamps every local delivery ``arrived_via = "plugin-<name>"``. This
    class exists so that id is a registered transport on the bus, which an
    actuation guard reads. Its ``allows`` is the base's: False for every name,
    since a plug-in gives no actuation consent."""

    kind = "plugin"

    def __init__(self, name: str) -> None:
        super().__init__(transport_id=plugin_transport_id(name))
        self.plugin_name = name

    def send(self, message: BusMessage) -> None:
        """Nothing: the host's local publishes do not travel to the child this way
        (the runner's link carries them)."""

    def subscribe(self, namespace, callback) -> None:
        pass

    def subscribe_all(self, callback) -> None:
        pass

    def unsubscribe(self, namespace, callback) -> None:
        pass

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    @property
    def is_connected(self) -> bool:
        return True


def plugin_transport_id(name: str) -> str:
    """The transport_id of plug-in ``name``'s entry on a host bus: ``plugin-<name>``."""
    return f"plugin-{name}"


def plugin_transport(bus, name: str) -> PluginTransport:
    """The ``plugin`` transport of plug-in ``name`` on ``bus``: the one attached,
    else a new one attached as a local connector. An id ``plugin-<name>`` held by
    a transport of another class raises ValueError (as the bus's attach does)."""
    tid = plugin_transport_id(name)
    for t in bus.connectors("local"):
        if getattr(t, "transport_id", None) == tid:
            if not isinstance(t, PluginTransport):
                raise ValueError(f"transport_id {tid!r} is held on the host bus by a "
                                 f"{type(t).__name__}, not a plug-in's entry")
            return t
    t = PluginTransport(name)
    bus.attach_connector(t, "local")
    return t


def apply_to_bus(bus, msg: BusMessage, source: str) -> None:
    """Put a plug-in child's frame on the host ``bus`` with ``source``
    (``plugin:<name>``), through the plug-in's entry: ``bus.publish_entry``, so
    the frame takes the full local publish path (whitelist, hooks, message log,
    every connector) and every local delivery is stamped ``arrived_via
    "plugin-<name>"`` (composebus 0.1.6, [REQ-BUS-PUBLISH-ENTRY]). The entry is
    attached here if the host has not attached it yet."""
    if not source.startswith(PLUGIN_SOURCE_PREFIX) or len(source) == len(PLUGIN_SOURCE_PREFIX):
        raise ValueError(f"apply_to_bus: source {source!r} is not 'plugin:<name>'")
    if msg.type is MessageType.STATE:
        frame = BusMessage(namespace=msg.namespace, type=MessageType.STATE, value=msg.value,
                           source=source)
    elif msg.type is MessageType.EVENT:
        frame = BusMessage(namespace=msg.namespace, type=MessageType.EVENT,
                           event_type=msg.event_type, data=dict(msg.data or {}), source=source)
    else:
        return
    entry = plugin_transport(bus, source[len(PLUGIN_SOURCE_PREFIX):])
    bus.publish_entry(frame, entry.transport_id)


def replay_in_child(bus, msg: BusMessage, source: str) -> None:
    """Replay a frame of the HOST onto the child's own bus with ``source``: a plain
    local publish, as before 0.1.6 (the child's bus is the plug-in's own)."""
    if msg.type is MessageType.STATE:
        bus.publish_state(msg.namespace, msg.value, source=source)
    elif msg.type is MessageType.EVENT:
        bus.publish_event(msg.namespace, msg.event_type, dict(msg.data or {}), source=source)


def give(plugin: Any, given: dict) -> None:
    """(0.6) Set what the host tells a plug-in, before its ``start``. A plug-in that has
    something fixed under such a name (a property, ``__slots__``) keeps it and runs on, and
    one that has a value of its own for ``data_dir`` keeps that."""
    for name, value in given.items():
        if name == "data_dir" and getattr(plugin, name, None) is not None:
            continue
        try:
            setattr(plugin, name, value)
        except AttributeError:
            pass


def shown(name: Any, most: int = NAME_SHOWN) -> str:
    """A name as it is kept and logged: at most ``NAME_SHOWN`` characters (or *most*)."""
    text = str(name)
    return text if len(text) <= most else text[:most - 1] + "…"


def last_words(stream) -> bytes:
    """What the child's error output holds now, at most ``LAST_WORDS`` bytes, without waiting:
    a grandchild that keeps the pipe open and writes on can't make the host wait or hold more."""
    try:
        fd = stream.fileno()
        os.set_blocking(fd, False)
        return os.read(fd, LAST_WORDS)
    except (OSError, ValueError, AttributeError):  # nothing there yet, or no pipe
        return b""


StatusSink = Callable[[str], None]

#: [CXC-PC-V05-UI-PROCESS] rule (2): the start failure of a port that is not recovered
UI_PORT_NOT_RECOVERED = "ui port not recovered"


def ui_argv_tokens(template: "list[str]", port: int) -> "list[str]":
    """The tokens the host appends to the runner's argument list: the ``port_arg``
    template with every ``{port}`` replaced by the decimal port."""
    return [t.replace("{port}", str(port)) for t in template]


def recover_ui_port(template: "list[str]", appended: "list[str]") -> int:
    """Recover the port by matching ``appended`` (the last ``len(template)`` tokens
    of the runner's own argument list) token by token against the ``port_arg``
    template. Returns an ``int`` from 1 to 65535 or raises ``RunnerRefused``
    naming "ui port not recovered"; it never chooses a port of its own."""
    def refuse(why: str):
        return RunnerRefused(f"{UI_PORT_NOT_RECOVERED}: {why} (template {template!r}, "
                             f"tokens {list(appended)!r})")
    if not template or len(appended) < len(template):
        raise refuse("fewer tokens than the template")
    tokens = list(appended[-len(template):])
    found: "set[str]" = set()
    for tmpl, tok in zip(template, tokens):
        pieces = tmpl.split("{port}")
        pattern = "([0-9]+)".join(re.escape(x) for x in pieces)
        m = re.fullmatch(pattern, tok)
        if m is None:
            raise refuse(f"token {tok!r} does not match {tmpl!r}")
        found.update(m.groups())
    if len(found) != 1:
        raise refuse("the port text is missing or not the same in every place")
    port = int(next(iter(found)))
    if not 1 <= port <= 65535:
        raise refuse(f"port {port} is outside 1 to 65535")
    return port


#: the library's own health-poll period for an in-process plug-in (the
#: subprocess child polls at its own cadence); a host may also call tick()
HEALTH_POLL_S = 0.5


def survive_poll(poll: "Callable[[], Any]", what: str) -> "Callable[[], None]":
    """``poll`` wrapped so ONE Exception in it never ends the loop that calls it.

    compose_plugins depends on composebus only, so the shared guard
    (``composeio.source_bus.guarded_tick``) is not importable here. This is the ONE
    try/except of this package's own: the in-process health poll and the child's health poll
    both go through it. It behaves like the guard: the first failure of a run is logged with
    its traceback, later ones at counts 2, 4, 8 ... (a persistent fault is not a line per
    poll), the first good poll after a failure is logged once, and the next poll runs.
    ``BaseException`` is not caught.
    """
    log = logging.getLogger(__name__)
    failures = [0]

    def _poll() -> None:
        try:
            poll()
        except Exception as exc:  # noqa: BLE001 - the isolation boundary of ONE poll
            failures[0] += 1
            n = failures[0]
            if n == 1:
                log.error("%s failed (continuing): %r", what, exc, exc_info=True)
            elif n & (n - 1) == 0:
                log.error("%s has failed %d times in a row; last: %r", what, n, exc)
            return
        if failures[0]:
            log.warning("%s recovered after %d failure(s)", what, failures[0])
            failures[0] = 0

    return _poll


class _TrackingBus:
    """The bus as an in-process plug-in sees it: every call passes through, and
    every subscription is RECORDED so ``stop`` can remove them. composebus has
    no bus-level event unsubscribe, so event callbacks are removed from the
    namespace's subscriber list directly."""

    def __init__(self, bus):
        self._bus = bus
        self._subs: "list[tuple[str, str, Any]]" = []

    def __getattr__(self, name: str):
        return getattr(self._bus, name)

    def subscribe(self, namespace, callback):
        self._subs.append(("state", namespace, callback))
        return self._bus.subscribe(namespace, callback)

    def subscribe_events(self, namespace, callback):
        self._subs.append(("event", namespace, callback))
        return self._bus.subscribe_events(namespace, callback)

    def subscribe_pattern(self, pattern, callback):
        self._subs.append(("pattern", pattern, callback))
        return self._bus.subscribe_pattern(pattern, callback)

    def subscribe_receipts(self, name, callback):
        # A composebus without the call (PyPI's 0.1.6) is named, never a bare AttributeError.
        call = kernel_call(self._bus, "subscribe_receipts")
        self._subs.append(("receipt", name, callback))
        return call(name, callback)

    def on_message(self, callback):
        self._subs.append(("message", "", callback))
        return self._bus.on_message(callback)

    def unsubscribe_all(self) -> None:
        for kind, name, cb in reversed(self._subs):
            try:
                if kind == "pattern":
                    self._bus.unsubscribe_pattern(name, cb)
                elif kind == "message":
                    self._bus.off_message(cb)
                elif kind == "receipt":
                    self._bus.unsubscribe_receipts(name, cb)
                else:
                    ns = self._bus.get_namespace(name)
                    if ns is None:
                        continue
                    lst = ns._subscribers if kind == "state" else ns._event_subscribers
                    if cb in lst:
                        lst.remove(cb)
            except Exception:
                pass
        self._subs.clear()


class InprocessPlugin:
    """A plug-in instance running in the host process, on the host's bus.

    ``health_reason()`` is polled after start, on every ``tick()`` and by the
    library's own poll every ``HEALTH_POLL_S`` ([CXC-PC-LIFECYCLE-HEALTH]), so a
    plug-in that turns unwell after start is reported without the host having to
    drive a tick. ``stop`` removes every subscription the instance made."""

    level = "inprocess"
    #: (0.6) the attributes that the plug-in gets before ``start``; the manager sets them
    given: dict = {}

    def __init__(self, cls: type, config: Any, bus, on_status: StatusSink,
                 poll_s: "float | None" = None, ui: bool = False):
        self.cls, self.config, self.on_status = cls, config, on_status
        #: the manifest declares ``ui``: at this level the plug-in gets NO UI, so
        #: ``ui_port`` is None before start ([CXC-PC-V05-UI-PROCESS] rule (8))
        self.ui = ui
        self.poll_s = HEALTH_POLL_S if poll_s is None else poll_s   # read at run time
        self.bus = _TrackingBus(bus) if bus is not None else None
        self.instance = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._last: "str | None" = None

    def start(self) -> None:
        try:
            self.instance = self.cls(config=self.config)
            if self.ui:
                self.instance.ui_port = None
            give(self.instance, self.given)
            self.instance.start(self.bus)
        except Exception as exc:  # the host survives a plug-in that raises
            self.instance = None
            if self.bus is not None:
                self.bus.unsubscribe_all()
            self.on_status(f"failed(start raised {type(exc).__name__}: {exc})")
            return
        self.tick()
        threading.Thread(target=self._poll, daemon=True, name="inprocess-health").start()

    def _poll(self) -> None:
        # tick() already contains the health probe; what can still raise is on_status. The
        # package's one guard (survive_poll) keeps one exception from ending this loop.
        tick = survive_poll(self.tick, "in-process health poll")
        while not self._stop.wait(self.poll_s):
            tick()

    def tick(self) -> None:
        with self._lock:
            inst = self.instance
            if inst is None:
                return
            probe = getattr(inst, "health_reason", None)
            try:
                reason = probe() if callable(probe) else None
                status = f"degraded({reason})" if reason is not None else "running"
            except Exception as exc:
                status = f"failed(health_reason raised {type(exc).__name__}: {exc})"
            if status != self._last:
                self._last = status
                self.on_status(status)

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            if self.instance is not None:
                try:
                    self.instance.stop()
                finally:
                    self.instance = None
            if self.bus is not None:
                self.bus.unsubscribe_all()
            self._last = None
        self.on_status("stopped")

    @property
    def pid(self) -> "int | None":
        return None


def check_limits(queue_limit: int, write_timeout_s: float, queue_bytes: int = QUEUE_BYTES,
                 audiences_limit: int = AUDIENCES_LIMIT) -> None:
    """The limits of a link; a ValueError that names a wrong one."""
    for name, value, example in (("queue_limit", queue_limit, "1000"),
                                 ("queue_bytes", queue_bytes, str(QUEUE_BYTES)),
                                 ("audiences_limit", audiences_limit, "64")):
        if not value >= 1:
            raise ValueError(f"{name} {value!r} must be 1 or more, for example {example}")
    if not write_timeout_s > 0:
        raise ValueError(f"write_timeout_s {write_timeout_s!r} must be above 0, for example 300.0")


class _LimitedLog:
    """What was refused and dropped: one line a minute for each name and cause."""

    GAP_S = 60.0
    NAMES = 100                      # in a run; others are only counted

    def __init__(self, domain: str, steady: "Callable[[], float]"):
        self._domain, self._steady = domain, steady
        self._lock = threading.Lock()
        self._lines: "dict[tuple[str, str], list]" = {}     # (time of the last, left out since)

    def note(self, name: str, cause: str, text: str) -> None:
        now = self._steady()
        with self._lock:
            line = self._lines.get((name, cause))
            if line is None:
                if len(self._lines) >= self.NAMES:
                    return
                line = self._lines[name, cause] = [now - self.GAP_S, 0]
            elif now - line[0] < self.GAP_S:
                line[1] += 1
                return
            more, line[:] = line[1], [now, 0]
        logger.warning("plug-in %s: %s%s", self._domain, text,
                       f" ({more} more not logged)" if more else "")


class _Writer(threading.Thread):
    """The one thread that writes to a plug-in's link, and the queue in front of it.

    WHO HOLDS WHICH LOCK. ``_ready`` guards the queue. Publishers (any thread of the host),
    this thread, and whoever stops the plug-in take it, each only to change the queue in
    memory. It is NEVER held during a write, a log line or a call to the host: a write can
    last as long as the plug-in doesn't read, and whoever wanted the lock would wait with
    it, which for a publisher is the host's clock and, behind it, all other plug-ins. So
    this thread takes one line out under the lock, lets go, and then writes. Nobody else
    writes, so the link needs no lock of its own. The other locks of this module
    (``SubprocessPlugin._status_lock``, ``_LimitedLog._lock``) are held as shortly, and
    no thread takes one of the three while it holds another.

    HOW IT ENDS. After ``stop`` is written, when the link breaks, or within ``SLICE_S`` of
    :meth:`close`, also in the middle of a line. As a daemon it doesn't hold a host that ends.
    """

    SLICE_S = 0.25
    PIECE = 8192

    #: the bytes that may wait; the plug-in sets its own ``queue_bytes`` before the thread starts
    byte_limit = QUEUE_BYTES

    def __init__(self, sock: socket.socket, first: "Iterable[bytes]", limit: int,
                 timeout_s: float, broken: "Callable[[str], None]"):
        super().__init__(daemon=True, name="runner-writer")
        # a limit for sending alone. MSG_DONTWAIT doesn't hold on macOS for this kind of
        # socket, and a timeout of the socket object would end the reader's wait as well
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO,
                        struct.pack("ll", 0, int(self.SLICE_S * 1e6)))
        self._sock, self._limit, self._timeout_s, self._broken = sock, limit, timeout_s, broken
        self._bytes = 0                          # the bytes of the lines that wait
        self._ready = threading.Condition(threading.Lock())
        self._first = deque(first)               # configure and start: before all else
        self._waits: "deque[list]" = deque()     # [the name of a STATE or None, the line]
        self._oldest: "dict[str, list]" = {}     # a name -> its oldest entry that waits
        self._twice = 0                          # STATEs put while their name waited
        self._last: "bytes | None" = None        # stop: after all else
        self.closed = False                      # takes nothing more
        self._cut = False                        # ends in the middle of a line too
        self.replaced = self.dropped = 0

    def put(self, state: "str | None", line: bytes) -> bool:
        """Queue a bus message (``state``: the name if it is a STATE). False: dropped.

        A put costs the same however many wait: into a full queue a STATE takes the place of
        its name's, found by name, and the queue is gone through once only when a name waits
        twice, which happens only while it isn't full."""
        with self._ready:
            if self.closed:
                return True
            if len(self._waits) >= self._limit or self._bytes + len(line) > self.byte_limit:
                if self._twice:
                    self._newest_states()
                if state is not None and state in self._oldest:
                    self._replace(self._oldest[state], line)
                elif state is None and (len(self._waits) >= self._limit or (
                        self._bytes + len(line) > self.byte_limit and self._waits)):
                    self.dropped += 1
                    return False
                elif state is None or not (self._is_over(line) and self._take_place(state, line)):
                    self._add(state, line)
            else:
                self._add(state, line)
            self._ready.notify()
        return True

    def _is_over(self, line: bytes) -> bool:
        """Whether a STATE of a new name may not go to the end: the queue holds twice its limit in
        lines or in bytes. Below that, a STATE of a new name goes to the end all the same."""
        return len(self._waits) >= 2 * self._limit or (
            self._bytes + len(line) > 2 * self.byte_limit and bool(self._waits))

    def _take_place(self, state: str, line: bytes) -> bool:
        """A STATE of a new name, in a queue that holds twice its limit, takes the place of the
        oldest STATE that waits, which is removed and counts as ``states_replaced``; if that
        would pass twice the byte limit, the new one is removed instead. False when no STATE
        waits: the new STATE is added, and the next finds it. So the queue holds at most twice
        its limits and one line, however many names come."""
        if not self._oldest:
            return False
        self.replaced += 1
        oldest = next(iter(self._oldest))
        entry = self._oldest[oldest]
        if self._bytes - len(entry[1]) + len(line) > 2 * self.byte_limit:
            return True
        del self._oldest[oldest]
        entry[0] = state
        self._oldest[state] = entry
        self._bytes += len(line) - len(entry[1])
        entry[1] = line
        return True

    def _add(self, state: "str | None", line: bytes) -> None:
        entry = [state, line]
        self._waits.append(entry)
        self._bytes += len(line)
        if state is not None:
            if state in self._oldest:
                self._twice += 1
            else:
                self._oldest[state] = entry

    def _replace(self, entry: list, line: bytes) -> None:
        self._bytes += len(line) - len(entry[1])
        entry[1] = line
        self.replaced += 1

    def _newest_states(self) -> None:
        """Of each name only the newest STATE stays, in the place of the oldest."""
        place: "dict[str, list]" = {}
        kept: "deque[list]" = deque()
        for item in self._waits:
            if item[0] in place:
                place[item[0]][1] = item[1]
                self.replaced += 1
                continue
            kept.append(item)
            if item[0] is not None:
                place[item[0]] = item
        self._waits, self._oldest, self._twice = kept, place, 0
        self._bytes = sum(len(item[1]) for item in kept)

    def finish(self, line: bytes) -> None:
        """Write what waits, then ``line``, then end."""
        with self._ready:
            self._last = line
            self._ready.notify()

    def close(self) -> None:
        """Empty the queue, take nothing more, and end."""
        with self._ready:
            self.closed = self._cut = True
            self._last = None
            self._first.clear()
            self._waits.clear()
            self._oldest.clear()
            self._bytes = self._twice = 0
            self._ready.notify()

    def _next(self) -> "bytes | None":
        with self._ready:
            while not (self.closed or self._first or self._waits or self._last):
                self._ready.wait()
            if self._first:
                return self._first.popleft()
            if self._waits:
                entry = self._waits.popleft()
                if entry[0] is not None and self._oldest.get(entry[0]) is entry:
                    del self._oldest[entry[0]]   # a later one of that name: `_twice` counts it
                self._bytes -= len(entry[1])
                return entry[1]
            line, self._last = self._last, None  # stop; None when closed or after it
            self.closed = True
            return line

    def run(self) -> None:
        try:
            while (line := self._next()) is not None:
                self._write(line)
        except OSError as exc:
            self._broken(f"link broken: {exc}")

    def _write(self, line: bytes) -> None:
        """Write all of ``line``, in pieces that each come back after SLICE_S at the latest."""
        rest, taken = memoryview(line), time.monotonic()
        while rest and not self._cut:
            try:
                rest = rest[self._sock.send(rest[:self.PIECE]):]
                taken = time.monotonic()
            except BlockingIOError:              # no byte was taken in this slice
                if time.monotonic() - taken >= self._timeout_s:
                    raise TimeoutError(f"nothing read for {self._timeout_s:g}s") from None


@dataclass(kw_only=True, eq=False, repr=False)      # no repr: it would show the config
class SubprocessPlugin:
    """A plug-in in a CHILD process, bridged to the host bus over the pair."""

    level = "subprocess"
    REFUSED_KEPT = 100
    #: (0.6) as for InprocessPlugin. They go over the link, never on the command line or in
    #: the environment, where every program of the same user could read the token
    given: ClassVar[dict] = {}

    domain: str
    entry: str
    sys_path: "list[str]"
    config: dict
    bus: Any
    publishes: "set[tuple[str, str]]"
    subscribes: "set[tuple[str, str]]"
    on_status: StatusSink
    start_timeout: float = 15.0
    socketpair: "Callable[[], Any]" = make_socketpair
    #: [CXC-PC-V05-UI-PROCESS]: the ``port_arg`` template tokens and the port the
    #: host assigned; both None for a plug-in that declares no ``ui``
    ui_port_arg: "list[str] | None" = None
    ui_port: "int | None" = None
    #: (0.6) the kinds it may send, and the entries of what it may read
    notice_publishes: "Iterable[str]" = ()
    notice_subscribes: "Iterable[str]" = ()
    queue_limit: int = 1000
    queue_bytes: int = QUEUE_BYTES
    write_timeout_s: float = 300.0
    audiences_limit: int = AUDIENCES_LIMIT
    steady: "Callable[[], float]" = time.monotonic
    #: the longest line that the host reads from the child, its end not counted
    LINE_MAX: ClassVar[int] = LINE_MAX

    def __post_init__(self) -> None:
        check_limits(self.queue_limit, self.write_timeout_s, self.queue_bytes,
                     self.audiences_limit)
        if (self.ui_port_arg is None) != (self.ui_port is None):
            raise RunnerRefused("ui_port_arg and ui_port are given together or not at all")
        self.notice_publishes = frozenset(self.notice_publishes)
        self.notice_subscribes = tuple(self.notice_subscribes)
        self.tag = f"plugin:{self.domain}"
        self.proc: "subprocess.Popen | None" = None
        self.sock: "socket.socket | None" = None
        self.refused_frames: list[str] = []      # the first REFUSED_KEPT of this run
        self._refused = 0
        self.heavy = {"prescan": 0, "exact": 0}   # refused for its weight, by where it was seen
        self._audiences: "dict[str, set[str]]" = {}   # kind -> the audiences of this run
        self._log = _LimitedLog(self.domain, self.steady)
        self._writer: "_Writer | None" = None
        self.status = "stopped"
        self._status_lock = threading.Lock()     # only for the change itself, see _set
        self._started = threading.Event()
        self._stopping = False
        self._reader: "threading.Thread | None" = None

    # ---- lifecycle -------------------------------------------------------- #
    def start(self) -> None:
        self._stopping, self.status = False, "stopped"
        if self.bus is not None:
            # (composebus 0.1.6, [REQ-BUS-PUBLISH-ENTRY]) the host attaches this
            # plug-in's entry, ``plugin-<domain>``, before any child frame can
            # arrive: each frame goes on the bus through ``publish_entry`` under it.
            plugin_transport(self.bus, self.domain)
        host_end, child_end = self.socketpair()   # refuses unless AF_UNIX
        if host_end.family != socket.AF_UNIX:      # belt and braces
            raise RunnerRefused("subprocess runner REFUSES TO START: link is not AF_UNIX")
        first = [ctl_frame("configure", domain=self.domain, entry=self.entry,
                           sys_path=self.sys_path, config=self.config,
                           publishes=sorted(self.publishes),
                           subscribes=sorted(self.subscribes),
                           ui_port_arg=self.ui_port_arg, given=self.given), ctl_frame("start")]
        fd = child_end.fileno()
        os.set_inheritable(fd, True)
        argv = [sys.executable, "-m", "compose_plugins._child", "--fd", str(fd)]
        if self.ui_port is not None:
            argv += ui_argv_tokens(self.ui_port_arg, self.ui_port)
        self.proc = subprocess.Popen(
            argv,
            pass_fds=(fd,), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, close_fds=True)
        child_end.close()
        self.sock = host_end
        self._rfile = host_end.makefile("rb")
        self._writer = _Writer(host_end, first, self.queue_limit, self.write_timeout_s,
                               self._link_broken)
        self._writer.byte_limit = self.queue_bytes
        self._reader = threading.Thread(target=self._read_loop, daemon=True,
                                        name=f"runner-{self.domain}")
        self._reader.start()
        self._writer.start()
        if self.bus is not None:
            self.bus.on_message(self._from_host_bus)
        if not self._started.wait(self.start_timeout):
            self._fail(f"no start handshake within {self.start_timeout}s")
        elif self._stopping and self.proc.poll() is None:
            self.stop()                          # it was stopped before there was a process

    def tick(self) -> None:
        """Health arrives as frames; nothing to poll."""

    def stop(self) -> None:
        self._stopping = True
        if self.bus is not None:
            self.bus.off_message(self._from_host_bus)
        if self.proc is not None and self.proc.poll() is None:
            try:
                self._writer.finish(ctl_frame("stop"))
                self.proc.wait(timeout=5)
            except Exception:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self._close()
        self._set("stopped")
        self._started.set()                      # a start that still waits ends now

    def counts(self) -> "dict[str, int]":
        """(0.6) What this run replaced and dropped in its queue, and refused to publish."""
        w = self._writer
        return {"states_replaced": w.replaced if w else 0, "events_dropped": w.dropped if w else 0,
                "publishes_refused": self._refused}

    @property
    def pid(self) -> "int | None":
        return self.proc.pid if self.proc else None

    def is_up(self) -> bool:
        """The runner process is alive and the plug-in has not failed or stopped."""
        return (self.proc is not None and self.proc.poll() is None
                and not self.status.startswith(("failed", "stopped")))

    # ---- internals -------------------------------------------------------- #
    def _set(self, status: str) -> bool:
        """Take ``status`` and tell the host; False when the run has failed, which stays.
        The host is told without the lock, since it may wait for another thread in there.
        If a failure overtook this call meanwhile, the host hears that last."""
        # a reason can be the plug-in's own words, of any length
        status = shown(self._without_token(status), STATUS_SHOWN)
        with self._status_lock:
            if self.status.startswith("failed"):
                return False
            self.status = status
        if status.startswith("failed"):
            self._end_link()
        self.on_status(status)
        if self.status != status:
            self.on_status(self.status)
        return True

    def _without_token(self, text: str) -> str:
        token = (self.given.get("ui_home") or {}).get("token")
        return text.replace(token, "<token>") if token else text

    def _fail(self, reason: str) -> None:
        if self._set(f"failed({reason})"):
            self._started.set()

    def _end_link(self) -> None:
        if self._writer is not None:
            self._writer.close()
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()

    def _link_broken(self, reason: str) -> None:
        if not self._stopping:
            self._fail(reason)

    def _close(self) -> None:
        if self._writer is not None:
            self._writer.close()
            # it ends in a slice; the limit is for a status sink of the host that holds it
            if self._writer.is_alive() and self._writer is not threading.current_thread():
                self._writer.join(2)
        try:
            if self.sock is not None:
                self.sock.close()
        except OSError:
            pass

    def _from_host_bus(self, msg: BusMessage) -> None:
        if msg.source == self.tag or self._writer.closed:
            return  # our own child's traffic: never echo it back
        state = msg.type is MessageType.STATE
        if (msg.namespace, msg.type.name) in self.subscribes or (
                state and self._hears(msg.namespace)):
            if not self._writer.put(msg.namespace if state else None, frame_from_message(msg)):
                name = shown(msg.namespace)
                self._log.note(name, "dropped", f"EVENT {name!r} dropped: it isn't reading")

    def _hears(self, name: str) -> bool:
        return bool(self.notice_subscribes) and is_notice(name) and any(
            notice_covers(entry, name) for entry in self.notice_subscribes)

    def _refuse(self, name: Any, typ: str, kind: "str | None" = None) -> None:
        """Count and log what the plug-in may not publish; it runs on. ``kind``: a notice of a
        kind that has reached its audiences, logged once a minute for the kind; ``""``: a
        notice too large, a bad frame."""
        self._refused += 1                       # only the reader comes here
        name = shown(name)
        if len(self.refused_frames) < self.REFUSED_KEPT:
            self.refused_frames.append(f"{name}:{typ}")
        why, key, cause = "not declared in manifest.json", name, "refused"
        if kind == "":
            why, cause = f"bad-frame, larger than {NOTICE_MAX // 1024} KiB", "bad-frame"
        elif kind is not None:
            why = f'"{kind}" has reached its {self.audiences_limit} audiences of this run'
            key, cause = f"notice/*/{kind}", "audiences"
        elif typ == "STATE" and is_notice(name):
            why = f'add "{name.split("/")[2]}" to notices.publishes in manifest.json'
        self._log.note(key, cause, self._without_token(f"{typ} {name!r} refused: {why}"))

    def _new_audience_refused(self, msg: BusMessage) -> "str | None":
        """The kind of a notice to an audience beyond ``audiences_limit``, else None."""
        if not is_notice(msg.namespace):
            return None
        _, audience, kind = msg.namespace.split("/")
        seen = self._audiences.setdefault(kind, set())
        if audience not in seen:
            if len(seen) >= self.audiences_limit:
                return kind
            seen.add(audience)
        return None

    def _lines(self) -> "Iterator[bytes]":
        """What the child sends, to the end of the stream. A child that ends with the host's
        bytes unread RESETS the link on Linux, where macOS gives an end of file: the same end,
        and ``_on_eof`` reads the reason from the child's exit. A line longer than ``LINE_MAX``
        is never held whole: the plug-in fails."""
        try:
            while raw := self._rfile.readline(self.LINE_MAX + 1):
                if len(raw) > self.LINE_MAX and not raw.endswith(b"\n"):
                    self._fail("protocol: line too long")
                    return
                yield raw
        except ConnectionResetError:
            return

    def _read_loop(self) -> None:
        try:
            for raw in self._lines():
                self._handle_line(raw)
                if self.status.startswith("failed"):
                    break
        except Exception as exc:  # the host's loop never dies with the child
            self._fail(f"reader error {type(exc).__name__}: {exc}")
        finally:
            self._on_eof()

    def _may_publish(self, msg: BusMessage) -> bool:
        return (msg.namespace, msg.type.name) in self.publishes or (
            msg.type is MessageType.STATE and is_notice(msg.namespace)
            and msg.namespace.split("/")[2] in self.notice_publishes)

    def _refuse_heavy(self, where: str, name: Any = None, typ: Any = None,
                      digits: bool = False) -> None:
        """Count and log a message over its weight; the plug-in runs on. Only the reader comes
        here. *where*: ``prescan`` (the raw line, name unknown) or ``exact`` (after its parse).
        *digits*: a prescan that found a number of more than ``DIGITS_MAX`` digits."""
        self._refused += 1
        self.heavy[where] += 1
        name = shown("?" if name is None else name)
        typ = shown("?" if typ is None else typ, 20).upper()
        if len(self.refused_frames) < self.REFUSED_KEPT:
            self.refused_frames.append(f"{name}:{typ}")
        why = (f"it holds a run of more than {DIGITS_MAX} digits" if digits else
               f"it weighs more than {MESSAGE_WEIGHT_MAX // 1024} KiB decoded ({where})")
        self._log.note("line", "too-heavy", self._without_token(f"{typ} {name!r} refused: {why}"))

    def _handle_line(self, raw: bytes) -> None:
        if too_heavy_unparsed(raw):
            self._refuse_heavy("prescan")
            return
        if has_long_digit_run(raw):
            self._refuse_heavy("prescan", digits=True)
            return
        try:
            obj = json.loads(raw)
        except ValueError:
            self._fail(f"protocol: a line from the child is not JSON: {raw[:80]!r}")
            return
        if not isinstance(obj, dict):
            self._fail(f"protocol: a line from the child is not one JSON object: {raw[:80]!r}")
            return
        # the reason of a control frame is the one text that is cut and kept; all else is weighed
        if is_too_heavy({k: v for k, v in obj.items() if not (k == "reason" and isinstance(v, str))}):
            self._refuse_heavy("exact", obj.get("ns"), obj.get("type"))
            return
        if "_ctl" in obj:
            ctl = obj["_ctl"]
            if ctl not in CTL_TO_HOST:
                self._fail(f"protocol: control frame _ctl={ctl!r} refused (child may "
                           f"send only {list(CTL_TO_HOST)})")
                return
            if ctl == "health":
                self._set("running")
                self._started.set()
            else:
                self._set(f"degraded({obj.get('reason')})")
                self._started.set()
            return
        try:
            msg = BusMessage.from_json(obj)
        except Exception as exc:
            self._fail(f"protocol: bad bus frame ({type(exc).__name__}: {exc})")
            return
        self._publish(msg, len(raw))

    def _publish(self, msg: BusMessage, size: int) -> None:
        """Put a bus message of the child on the host bus, or refuse it; *size*: its line's."""
        if not self._may_publish(msg):
            self._refuse(msg.namespace, msg.type.name)
        elif size > NOTICE_MAX and is_notice(msg.namespace):
            self._refuse(msg.namespace, msg.type.name, "")
        elif (kind := self._new_audience_refused(msg)) is not None:
            self._refuse(msg.namespace, msg.type.name, kind)
        elif self.bus is not None:
            apply_to_bus(self.bus, msg, self.tag)

    def _on_eof(self) -> None:
        proc = self.proc
        if proc is None:
            return
        try:
            code = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            code = proc.wait(timeout=5)
        if self._stopping and code == 0:
            return
        err = b""
        try:
            err = last_words(proc.stderr) if proc.stderr else b""
        except Exception:
            pass
        last = err.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
        if code < 0:
            reason = f"killed by signal {signal.Signals(-code).name}"
        else:
            reason = f"exit code {code}"
        if last[0]:
            reason += f": {last[0]}"
        if not self._stopping or code != 0:
            self._fail(reason)
