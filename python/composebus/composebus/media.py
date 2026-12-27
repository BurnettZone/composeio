"""The ComposeBus media lane: frames on a lane of their own (spec 108,
[SPEC:BUS-MEDIA-LANE]).

What is here, and has no I/O of its own:

* the frame codec (CMP-MEDIA-FRAME-CODEC): ``pack_frame`` / ``unpack_frame``, the 28-byte
  little-endian header of IF-MEDIA-FRAME-HEADER;
* the lane interface (CMP-MEDIA-LANE-API): ``MediaLaneTransport`` with ``publish_media``,
  ``subscribe_media`` and ``counters``, the sequence per (lane, variant), the newest-wins slot
  of a ``MediaSubscription``, the over-budget holder, and the media kind gate
  ``require_media_link``;
* the in-process lane (CMP-MEDIA-LANE-IN-PROCESS), for tests and for lanes inside one process.

The MQTT lane (a second MQTT connection) is ``composeio.media_lane_mqtt``. A frame is NOT a bus
message: the kernel ``ComposeIOBus`` is not changed and never sees one. A bus that never opens a
lane never imports this module.

THE TIME RULE (REQ-MEDIA-TIME, the bus bridge's rule for time). The header
always carries the producer's ``present_at_ms``. A receiver acts on it, and counts ``late``, only
when the lane's link declares ``clock_shared`` True. Otherwise it treats it as now (the frame's
``present_at`` is None) and counts ``present_at_degraded``. Late and age are judged with the
kernel's ``ComposeIOBus.bus_time()`` (the wall clock held so it never goes back) when the lane is
given its bus, and with the same rule on this module's own clock when not. ``age_ms`` (bus time
minus ``capture_ms``) is always given; across two hosts' clocks it is an estimate.

THE GATE (REQ-MEDIA-LINK-KIND-GATE). A lane starts only on a link that declares media AND a
``media_bytes_per_s`` (unknown is read as the weakest: no route over a link of unknown rate)
other than 0 (a budget of 0 carries no media), and never on a link the operator marks as
reaching beyond the home network (such a link carries state, event and log one way only).

This module imports only the standard library and composebus.
"""
from __future__ import annotations

import dataclasses
import logging
import math
import re
import struct
import threading
import time
from abc import ABC, abstractmethod
from collections import OrderedDict, deque
from typing import Callable, Dict, List, NamedTuple, Optional, Tuple

from composebus.transport_contract import LINK_IN_PROCESS, LinkDeclaration

logger = logging.getLogger("composebus.media")

# --------------------------------------------------------------------------- #
# IF-MEDIA-FRAME-HEADER
# --------------------------------------------------------------------------- #

#: ``43 4D 45 44``, the ASCII text CMED.
MAGIC = b"CMED"
HEADER_VERSION = 1
HEADER_LENGTH = 28
#: magic, header_version, header_length, sequence, capture_ms, present_at_ms, flags
_HEADER = struct.Struct("<4sBBIQQH")
assert _HEADER.size == HEADER_LENGTH

_U32 = 0xFFFFFFFF
_U64 = 0xFFFFFFFFFFFFFFFF
_U16 = 0xFFFF
_HALF = 1 << 31

#: The ``ID`` pattern of IF-MEDIA-VARIANT: lane names and variant ids (they appear in a topic).
ID_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,31}")

#: A subscription is ``stalled`` after this long without a frame (Q-MEDIA-NO-SIGNAL-DEFAULT:
#: 2000 ms, one number with MAKER-SPEC-CAMBUS).
DEFAULT_NO_SIGNAL_AFTER_MS = 2000
#: A producer's budget window (CFG-MEDIA-DEFAULTS).
BUDGET_WINDOW_S = 1.0
#: How often a publisher holding a frame checks whether its window allows it.
PUMP_POLL_S = 0.005
#: How long ``stop()`` gives the subscriptions' threads and the pump, TOGETHER, to end.
STOP_JOIN_S = 1.5

#: A lane's ``media_bytes_per_s`` left out (it has no default: IF-MEDIA-LIBRARY-SURFACE).
_NO_BUDGET = object()


def require_budget(media_bytes_per_s, owner: str):
    """``media_bytes_per_s`` unless it was left out, which raises ValueError naming it."""
    if media_bytes_per_s is _NO_BUDGET:
        raise ValueError(f"{owner} needs media_bytes_per_s (bytes a second, from the app's "
                         f"configuration; there is no default)")
    return media_bytes_per_s


class MalformedFrame(ValueError):
    """A payload that fails rule (1) of IF-MEDIA-FRAME-HEADER."""


class MediaFrameTooLarge(ValueError):
    """A frame the lane refuses at publish for its size: over the link's ``max_payload_bytes``,
    or over a limit of the lane's network. Only that frame is refused; a lane's
    ``_check_payload`` raises this for a size limit, so a publisher can skip the frame."""


class MediaRouteRefused(RuntimeError):
    """A media route on a link that does not declare media (REQ-MEDIA-LINK-KIND-GATE)."""


class MediaFrameParts(NamedTuple):
    sequence: int
    capture_ms: int
    present_at_ms: int
    flags: int
    data: bytes
    header_length: int


def check_id(name: str, value) -> str:
    """``value`` if it matches ``ID``; else ValueError naming ``name``."""
    if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
        raise ValueError(f"{name} must match [a-z][a-z0-9_]{{0,31}}, got {value!r}")
    return value


def _check_uint(name: str, value, top: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= top:
        raise ValueError(f"{name} must be an int from 0 to {top}, got {value!r}")
    return value


def pack_frame(sequence: int, capture_ms: int, present_at_ms: int, flags: int,
               data: bytes) -> bytes:
    """One version-1 frame: the 28-byte header, then ``data`` (at least one byte)."""
    _check_uint("sequence", sequence, _U32)
    _check_uint("capture_ms", capture_ms, _U64)
    _check_uint("present_at_ms", present_at_ms, _U64)
    _check_uint("flags", flags, _U16)
    if not isinstance(data, (bytes, bytearray, memoryview)) or len(data) < 1:
        raise ValueError("data must be at least one byte of bytes")
    return _HEADER.pack(MAGIC, HEADER_VERSION, HEADER_LENGTH, sequence, capture_ms,
                        present_at_ms, flags) + bytes(data)


def unpack_frame(buf: bytes) -> MediaFrameParts:
    """Read one frame by rule (1); raises MalformedFrame naming what failed. A
    ``header_length`` above 28 is accepted and the extra header bytes are skipped."""
    buf = bytes(buf)
    if len(buf) < HEADER_LENGTH:
        raise MalformedFrame(f"payload of {len(buf)} bytes is shorter than {HEADER_LENGTH}")
    magic, version, hlen, seq, cap, pres, flags = _HEADER.unpack_from(buf, 0)
    if magic != MAGIC:
        raise MalformedFrame(f"magic {magic.hex()} is not {MAGIC.hex()}")
    if version != HEADER_VERSION:
        raise MalformedFrame(f"header_version {version} is not {HEADER_VERSION}")
    if hlen < HEADER_LENGTH or hlen > len(buf):
        raise MalformedFrame(f"header_length {hlen} is below {HEADER_LENGTH} or above the "
                             f"payload length {len(buf)}")
    if hlen == len(buf):
        raise MalformedFrame("no codec bytes")
    return MediaFrameParts(seq, cap, pres, flags, buf[hlen:], hlen)


def seq_newer(sequence: int, last: int) -> bool:
    """Serial arithmetic of rule (3): (sequence - last) mod 2^32 is 1 to 2^31 - 1."""
    return 1 <= ((sequence - last) & _U32) <= _HALF - 1


def present_at_to_ms(present_at) -> int:
    """The envelope's seconds as the header's milliseconds, rounded; None is 0."""
    if present_at is None:
        return 0
    ms = None
    if isinstance(present_at, (int, float)) and not isinstance(present_at, bool):
        try:
            if math.isfinite(present_at) and present_at > 0:
                ms = int(round(present_at * 1000))
        except OverflowError:                     # too large for a float
            pass
    if ms is None or ms > _U64:
        shown = (f"an integer of {present_at.bit_length()} bits"
                 if isinstance(present_at, int) and present_at.bit_length() > 64
                 else repr(present_at))
        raise ValueError(f"present_at must be None or a finite number of unix seconds "
                         f"greater than 0 whose milliseconds fit 64 bits, got {shown}")
    return ms


def media_topic(lane: str, variant: str) -> str:
    """The frame topic of IF-MEDIA-NAMESPACES: a bare topic, outside ``composeio/``."""
    return f"_media/{check_id('lane', lane)}/{check_id('variant', variant)}"


def require_media_link(link, *, name: str = "link", beyond_home: bool = False) -> None:
    """Refuse a media route unless ``link`` is a LinkDeclaration whose ``carried_kinds``
    holds ``media`` and which declares a ``media_bytes_per_s``, and unless the operator has
    marked it as reaching beyond the home network (``beyond_home`` True). Unknown
    (``carried_kinds`` or ``media_bytes_per_s`` None) is refused: unknown is read as the
    weakest. A budget of 0 is refused: the link carries no media. The message names the link."""
    if beyond_home is not False:
        if beyond_home is not True:
            raise ValueError(f"beyond_home must be True or False, got {beyond_home!r}")
        raise MediaRouteRefused(
            f"media route refused: {name} is marked as reaching beyond the home network, and "
            f"such a link carries state, event and log one way only, never media")
    if not isinstance(link, LinkDeclaration):
        raise MediaRouteRefused(
            f"media route refused: {name} is not a LinkDeclaration ({link!r})")
    if link.carried_kinds is None:
        raise MediaRouteRefused(
            f"media route refused: {name} declares carried_kinds None (unknown), and unknown "
            f"is never read as carrying media")
    if "media" not in link.carried_kinds:
        raise MediaRouteRefused(
            f"media route refused: {name} carries {sorted(link.carried_kinds)}, not media")
    if getattr(link, "media_bytes_per_s", None) is None:
        raise MediaRouteRefused(
            f"media route refused: {name} declares media_bytes_per_s None (unknown), and a "
            f"link of unknown rate is read as the weakest: configure the lane's "
            f"media_bytes_per_s")
    if link.media_bytes_per_s == 0:
        raise MediaRouteRefused(
            f"media route refused: {name} declares media_bytes_per_s 0, so the link carries "
            f"no media")


@dataclasses.dataclass(frozen=True)
class MediaFrame:
    """One delivered frame. ``present_at`` is float unix seconds or None (none, or treated as
    now on a link without a shared clock); ``age_ms`` is the receiver's wall clock minus
    ``capture_ms``, at least 0, an estimate across two hosts' clocks."""
    sequence: int
    capture_ms: int
    present_at: Optional[float]
    flags: int
    data: bytes
    age_ms: int


_COUNTERS = ("received", "delivered", "superseded", "dropped_oversize", "dropped_malformed",
             "dropped_out_of_order", "late", "present_at_degraded")


class HeldWallClock:
    """The kernel's bus-time rule for a lane given no bus: the wall clock (unix seconds),
    held so it never goes back (``ComposeIOBus.bus_time``)."""

    def __init__(self, wall: Callable[[], float] = time.time):
        self._wall = wall
        self._last: Optional[float] = None
        self._lock = threading.Lock()

    def __call__(self) -> float:
        now = self._wall()
        with self._lock:
            if self._last is not None and now < self._last:
                return self._last
            self._last = now
            return now


@dataclasses.dataclass(frozen=True)
class MediaSubscriptionOptions:
    """The optional settings of a ``MediaSubscription``. Each default is the one the lane applies
    when it is not told otherwise: ``no_signal_after_ms`` the 2000 of CFG-MEDIA-DEFAULTS,
    ``clock_shared`` False (a link that does not declare a shared clock), ``bus_time`` a
    ``HeldWallClock`` of its own, ``monotonic`` ``time.monotonic``, ``on_close`` None. The lane
    (``subscribe_media``) always gives every one of them."""
    no_signal_after_ms: float = DEFAULT_NO_SIGNAL_AFTER_MS
    clock_shared: bool = False
    bus_time: Callable[[], float] = dataclasses.field(default_factory=HeldWallClock)
    monotonic: Callable[[], float] = time.monotonic
    on_close: Optional[Callable[["MediaSubscription"], None]] = None


class MediaSubscription:
    """One subscriber of one (lane, variant): a one-frame slot, newest wins.

    The lane's network side calls ``offer(payload)``; it never blocks on the callback. A
    thread of the subscription takes the frame from the slot and calls ``callback(frame)``.
    ``received == delivered + superseded + dropped_oversize + dropped_malformed +
    dropped_out_of_order + waiting()``.

    Rule (3) compares a sequence with the LAST ACCEPTED one (the frame in the slot or the one
    last delivered): comparing with the last delivered only would let an older frame replace a
    newer one waiting in the slot. The first frame, and the first after a stall, are newer.
    """

    def __init__(self, lane: str, variant: str, callback: Callable[[MediaFrame], None],
                 max_frame_bytes: int, *,
                 options: Optional[MediaSubscriptionOptions] = None):
        options = options if options is not None else MediaSubscriptionOptions()
        self.lane = lane
        self.variant = variant
        self.max_frame_bytes = max_frame_bytes
        self.no_signal_after_ms = options.no_signal_after_ms
        self.clock_shared = options.clock_shared
        self._callback = callback
        self._bus_time = options.bus_time
        self._mono = options.monotonic
        self._on_close = options.on_close
        self._cond = threading.Condition()
        self._counts = dict.fromkeys(_COUNTERS, 0)
        self._slot: Optional[Tuple[MediaFrameParts, Optional[float]]] = None
        self._busy = False
        self._closed = False
        self._stuck = False                       # counted as stuck by the lane's stop()
        self._last_seq: Optional[int] = None
        self._last_accept: Optional[float] = None
        self._since = self._mono()
        self._last_age_ms: Optional[int] = None
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name=f"media-sub-{lane}/{variant}")
        self._thread.start()

    # -- the network side --------------------------------------------------- #
    def offer(self, payload: bytes) -> None:
        """One payload from the lane, on the lane's network thread. Never raises."""
        now = self._mono()
        with self._cond:
            if self._closed:
                return
            c = self._counts
            c["received"] += 1
            try:
                parts = unpack_frame(payload)
            except MalformedFrame:
                c["dropped_malformed"] += 1
                return
            if len(parts.data) > self.max_frame_bytes:
                c["dropped_oversize"] += 1
                return
            if (self._last_seq is not None and not self._stalled_at(now)
                    and not seq_newer(parts.sequence, self._last_seq)):
                c["dropped_out_of_order"] += 1
                return
            self._last_seq = parts.sequence
            self._last_accept = now
            present_at = None
            if parts.present_at_ms:
                if self.clock_shared:
                    present_at = parts.present_at_ms / 1000.0
                    if self._bus_time() * 1000.0 > parts.present_at_ms:
                        c["late"] += 1
                else:
                    c["present_at_degraded"] += 1
            if self._slot is not None:
                c["superseded"] += 1
            self._slot = (parts, present_at)
            self._cond.notify_all()

    # -- the subscription's thread ------------------------------------------ #
    def _run(self) -> None:
        while True:
            try:
                item = self._take()
                if item is None:
                    return
                self._deliver(*item)
            except Exception:  # noqa: BLE001 - a callback's fault never ends the subscription
                logger.exception("media callback for %s/%s raised; the next frame is "
                                 "delivered", self.lane, self.variant)

    def _take(self):
        """The frame in the slot, waiting for one; None once closed."""
        with self._cond:
            self._cond.wait_for(lambda: self._slot is not None or self._closed)
            if self._closed:
                return None
            parts, present_at = self._slot
            self._slot = None
            self._counts["delivered"] += 1
            self._busy = True
            age = max(0, int(round(self._bus_time() * 1000.0)) - parts.capture_ms)
            self._last_age_ms = age
            return parts, present_at, age

    def _deliver(self, parts: MediaFrameParts, present_at, age: int) -> None:
        frame = MediaFrame(parts.sequence, parts.capture_ms, present_at, parts.flags,
                           parts.data, age)
        try:
            self._callback(frame)
        finally:
            with self._cond:
                self._busy = False
                self._cond.notify_all()

    # -- reading ------------------------------------------------------------ #
    def _stalled_at(self, now: float) -> bool:
        ref = self._last_accept if self._last_accept is not None else self._since
        return (now - ref) * 1000.0 >= self.no_signal_after_ms

    @property
    def stalled(self) -> bool:
        """No frame accepted for ``no_signal_after_ms`` (counted from the subscription's start
        when none has come yet). A stalled lane is never shown as a live picture."""
        now = self._mono()
        with self._cond:
            return self._stalled_at(now)

    @property
    def last_age_ms(self) -> Optional[int]:
        with self._cond:
            return self._last_age_ms

    def counters(self) -> Dict[str, int]:
        with self._cond:
            return dict(self._counts)

    def waiting(self) -> int:
        """The frame waiting in the slot: 0 or 1."""
        with self._cond:
            return 0 if self._slot is None else 1

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """Wait until the slot is empty and no callback runs; True if it is."""
        with self._cond:
            return self._cond.wait_for(lambda: self._slot is None and not self._busy, timeout)

    def close(self) -> None:
        if self._signal_close():
            self._join(5)

    def _signal_close(self) -> bool:
        """Close without waiting for the thread; True when this call closed it."""
        with self._cond:
            if self._closed:
                return False
            self._closed = True
            self._slot = None
            self._cond.notify_all()
        if self._on_close is not None:
            self._on_close(self)
        return True

    def _join(self, timeout: float) -> bool:
        """Wait up to ``timeout`` seconds for the thread; True when it still runs (never for
        the thread that calls)."""
        if self._thread is threading.current_thread():
            return False
        self._thread.join(max(0.0, timeout))
        return self._thread.is_alive()


class MediaLaneTransport(ABC):
    """A media lane: ``publish_media`` / ``subscribe_media`` / ``counters`` over a link that
    declares media. ``start()`` checks the link first (``require_media_link``) and refuses to
    start on a refusal, before anything is sent.

    NEWEST WINS DOWN TO THE NETWORK. A frame goes to the network only when the
    budget window allows it AND the network is ready for that (lane, variant): ``_ready`` is
    False while the frame handed on before it has not yet been sent (a slow socket). Otherwise
    the frame waits in the holder, one per (lane, variant); a newer frame replaces the waiting
    one and the replaced one counts ``shed``. A frame still waiting at ``stop()`` counts
    ``shed`` too, so ``published + shed + send_failed`` is every frame offered.

    STOP. ``stop()`` first marks the lane stopped, under the lane's lock, and only then closes
    its subscriptions and its network. A ``publish_media`` or ``subscribe_media`` that has not
    taken the lock by then raises RuntimeError and reaches no network, so a publisher racing
    ``stop()`` never re-opens a connection after it. A closed lane refuses all work first,
    whatever the frame. Every subscription is told to close before any is waited for, and their
    threads share one deadline (``STOP_JOIN_S``): a thread whose callback still runs then is
    left (it is a daemon), counted ``stuck_callbacks`` and logged once.

    A subclass implements ``_send(lane, variant, payload) -> bool`` (True when the payload
    was handed to the network), ``_subscribe(lane, variant, offer)`` and
    ``_unsubscribe(lane, variant, offer)``, and may extend ``_ready``, ``_connect_failures``,
    ``_check_payload``, ``_start`` and ``_stop``.
    """

    def __init__(self, link: LinkDeclaration, *, clock: Optional[Callable[[], float]] = None,
                 monotonic: Optional[Callable[[], float]] = None, beyond_home: bool = False):
        """``clock``: a callable of unix seconds that judges late and age; an app passes its
        bus's ``bus_time`` (REQ-MEDIA-TIME); without one, a ``HeldWallClock``.
        ``beyond_home``: the operator's mark that this lane's link reaches beyond the home
        network (refused at start)."""
        if clock is not None and not callable(clock):
            raise ValueError(f"clock must be a callable of unix seconds, got {clock!r}")
        self.link = link
        self._bus_time = clock or HeldWallClock()
        self.beyond_home = beyond_home
        self._mono = monotonic or time.monotonic
        self._lock = threading.RLock()
        self._seq: Dict[Tuple[str, str], int] = {}
        self._held: "OrderedDict[Tuple[str, str], Tuple[bytes, int, int]]" = OrderedDict()
        self._window: deque = deque()               # (monotonic s, payload bytes)
        self._window_bytes = 0
        self._counts = {"published": 0, "shed": 0, "send_failed": 0, "stuck_callbacks": 0}
        self._published: Dict[Tuple[str, str], int] = {}
        self._subs: List[MediaSubscription] = []
        self._started = False
        self._pump_stop = threading.Event()
        self._pump_thread: Optional[threading.Thread] = None

    # -- lifecycle ---------------------------------------------------------- #
    @property
    def started(self) -> bool:
        return self._started

    def start(self) -> "MediaLaneTransport":
        require_media_link(self.link, name=f"the {type(self).__name__} link",
                           beyond_home=self.beyond_home)
        with self._lock:
            if not self._started:
                self._start()
                self._started = True
        return self

    def stop(self) -> None:
        deadline = time.monotonic() + STOP_JOIN_S
        with self._lock:
            was_started, self._started = self._started, False   # closed before anything else
            subs = list(self._subs)
        for s in subs:
            s._signal_close()                           # every one, before any is waited for
        self._pump_stop.set()
        t = self._pump_thread
        if t is not None and t is not threading.current_thread():
            t.join(max(0.0, deadline - time.monotonic()))
        with self._lock:
            self._counts["shed"] += len(self._held)     # dropped unsent: counted as shed
            self._held.clear()
            if was_started:
                self._stop()
        for s in subs:
            if s._join(deadline - time.monotonic()):
                self._count_stuck(s)

    def _count_stuck(self, sub: MediaSubscription) -> None:
        with self._lock:
            if sub._stuck:
                return
            sub._stuck = True
            self._counts["stuck_callbacks"] += 1
        logger.warning("media subscription %s/%s: its callback still runs after stop(); its "
                       "thread is left", sub.lane, sub.variant)

    def _start(self) -> None:
        """Open the lane's resources (none for a lane in memory)."""

    def _stop(self) -> None:
        """Close the lane's resources."""

    def _require_started(self) -> None:
        if not self._started:
            raise RuntimeError(f"{type(self).__name__} is not started (or is stopped): "
                               f"start() checks its link first (REQ-MEDIA-LINK-KIND-GATE)")

    # -- publishing ---------------------------------------------------------- #
    def publish_media(self, lane: str, variant: str, data: bytes, *, capture_ms: int,
                      present_at: Optional[float] = None) -> bool:
        """Send one frame of codec bytes. True when it was sent now; False when it is held
        under the budget, replaced a held frame (counted ``shed``) or the send failed
        (``send_failed``). Raises RuntimeError on a lane that is not started (or is stopped),
        whatever the frame; else ValueError naming a bad argument, and its subclass
        MediaFrameTooLarge for a frame the lane refuses for its size."""
        self._require_started()
        check_id("lane", lane)
        check_id("variant", variant)
        if not isinstance(data, (bytes, bytearray)) or len(data) < 1:
            raise ValueError("data must be at least one byte of bytes")
        _check_uint("capture_ms", capture_ms, _U64)
        pam = present_at_to_ms(present_at)
        self._check_payload(lane, variant, HEADER_LENGTH + len(data))
        key = (lane, variant)
        frame = (bytes(data), capture_ms, pam)
        with self._lock:
            self._require_started()                     # again: stop() may have begun
            now = self._mono()
            self._pump_locked(now)
            if key in self._held:
                self._held[key] = frame                 # the newer replaces the held one
                self._counts["shed"] += 1
                return False
            if self._ready(lane, variant) and self._window_allows(now, HEADER_LENGTH + len(data)):
                return self._emit(key, frame, now)
            self._held[key] = frame
            self._ensure_pump()
            return False

    def discard_held(self, lane: str, variant: str) -> bool:
        """Drop the frame the lane holds for (lane, variant), if any, and count it ``shed``.
        True when one was dropped. A frame already handed to the network is not held."""
        with self._lock:
            if self._held.pop((lane, variant), None) is None:
                return False
            self._counts["shed"] += 1
            return True

    def _check_payload(self, lane: str, variant: str, size: int) -> None:
        """Raise MediaFrameTooLarge when a payload of ``size`` bytes (header and codec bytes) is
        more than the link's ``max_payload_bytes``. A subclass may add a limit of its network's
        (the MQTT lane adds the broker's Maximum Packet Size), refused the same way."""
        mpb = self.link.max_payload_bytes
        if mpb is not None and size > mpb:
            raise MediaFrameTooLarge(
                f"data of {size - HEADER_LENGTH} bytes does not fit the link's "
                f"max_payload_bytes {mpb} with its {HEADER_LENGTH}-byte header")

    def _emit(self, key, frame, now: Optional[float] = None) -> bool:
        data, capture_ms, pam = frame
        seq = (self._seq.get(key, 0) + 1) & _U32
        self._seq[key] = seq
        payload = pack_frame(seq, capture_ms, pam, 0, data)
        try:
            ok = bool(self._send(key[0], key[1], payload))
        except Exception:  # noqa: BLE001 - a lane fault is counted, never raised to a source
            logger.exception("media send on %s/%s failed", *key)
            ok = False
        if ok:
            self._counts["published"] += 1
            self._published[key] = self._published.get(key, 0) + 1
            if getattr(self.link, "media_bytes_per_s", None) is not None:
                self._window.append((self._mono() if now is None else now, len(payload)))
                self._window_bytes += len(payload)
        else:
            self._counts["send_failed"] += 1
        return ok

    def _window_allows(self, now: float, size: int) -> bool:
        budget = getattr(self.link, "media_bytes_per_s", None)
        if budget is None:
            return True                                 # never after start (the gate)
        while self._window and now - self._window[0][0] >= BUDGET_WINDOW_S:
            self._window_bytes -= self._window.popleft()[1]
        if not self._window:
            return True                                 # nothing sent in the window
        return self._window_bytes + size <= budget

    def _pump_locked(self, now: float) -> None:
        for key, frame in list(self._held.items()):
            if not self._ready(*key):
                continue                                # its network still holds one
            if not self._window_allows(now, HEADER_LENGTH + len(frame[0])):
                return                                  # oldest first: no starvation
            del self._held[key]
            self._emit(key, frame, now)

    def _ready(self, lane: str, variant: str) -> bool:
        """True when the network has sent every frame of (lane, variant) handed to it."""
        return True

    def _connect_failures(self) -> int:
        """Failed connection attempts of the lane's network (0 for a lane in memory)."""
        return 0

    def pump(self) -> None:
        """Send a held frame if the window now allows it. The lane's own timer calls it."""
        with self._lock:
            if self._started:
                self._pump_locked(self._mono())

    def _ensure_pump(self) -> None:
        t = self._pump_thread
        if t is not None and t.is_alive():
            return
        self._pump_stop.clear()
        self._pump_thread = threading.Thread(target=self._pump_run, daemon=True,
                                             name=f"media-pump-{type(self).__name__}")
        self._pump_thread.start()

    def _pump_run(self) -> None:
        while not self._pump_stop.wait(PUMP_POLL_S):
            try:
                with self._lock:
                    if not self._held or not self._started:
                        self._pump_thread = None
                        return
                    self._pump_locked(self._mono())
            except Exception:  # noqa: BLE001 - the holder's timer survives a send fault
                logger.exception("media pump failed; it tries again")

    def last_sequence(self, lane: str, variant: str) -> Optional[int]:
        """The sequence of the last frame sent (or attempted) on (lane, variant), or None."""
        with self._lock:
            return self._seq.get((lane, variant))

    def published_count(self, lane: str, variant: str) -> int:
        """The frames of (lane, variant) handed to the network so far: a held frame counts when
        it is sent, a failed send never."""
        with self._lock:
            return self._published.get((lane, variant), 0)

    def counters(self) -> Dict[str, int]:
        """The publisher's ``published``, ``shed``, ``send_failed`` and ``stuck_callbacks``
        (subscription threads left running by ``stop()``), and the lane's
        ``connect_failures``."""
        with self._lock:
            out = dict(self._counts)
        out["connect_failures"] = self._connect_failures()
        return out

    # -- subscribing --------------------------------------------------------- #
    def subscribe_media(self, lane: str, variant: str, callback: Callable[[MediaFrame], None],
                        *, max_frame_bytes: int,
                        no_signal_after_ms=None) -> MediaSubscription:
        self._require_started()
        check_id("lane", lane)
        check_id("variant", variant)
        if not callable(callback):
            raise ValueError("callback must be callable")
        if (isinstance(max_frame_bytes, bool) or not isinstance(max_frame_bytes, int)
                or not 1 <= max_frame_bytes <= 16777216):
            raise ValueError(f"max_frame_bytes must be an int from 1 to 16777216, "
                             f"got {max_frame_bytes!r}")
        if no_signal_after_ms is None:
            no_signal_after_ms = DEFAULT_NO_SIGNAL_AFTER_MS
        if (isinstance(no_signal_after_ms, bool)
                or not isinstance(no_signal_after_ms, (int, float))
                or not math.isfinite(no_signal_after_ms) or no_signal_after_ms <= 0):
            raise ValueError(f"no_signal_after_ms must be a finite number above 0, "
                             f"got {no_signal_after_ms!r}")
        sub = MediaSubscription(lane, variant, callback, max_frame_bytes,
                                options=MediaSubscriptionOptions(
                                    no_signal_after_ms=no_signal_after_ms,
                                    clock_shared=getattr(self.link, "clock_shared", None) is True,
                                    bus_time=self._bus_time, monotonic=self._mono,
                                    on_close=self._closed_sub))
        with self._lock:
            started = self._started
            if started:
                self._subs.append(sub)
        try:
            if not started:
                self._require_started()                 # stop() began: refused
            self._subscribe(lane, variant, sub.offer)
        except BaseException:
            sub.close()
            raise
        return sub

    def _closed_sub(self, sub: MediaSubscription) -> None:
        with self._lock:
            if sub in self._subs:
                self._subs.remove(sub)
        try:
            self._unsubscribe(sub.lane, sub.variant, sub.offer)
        except Exception:  # noqa: BLE001
            logger.exception("media unsubscribe of %s/%s failed", sub.lane, sub.variant)

    # -- the network, by implementation ------------------------------------- #
    @abstractmethod
    def _send(self, lane: str, variant: str, payload: bytes) -> bool: ...

    @abstractmethod
    def _subscribe(self, lane: str, variant: str, offer: Callable[[bytes], None]) -> None: ...

    @abstractmethod
    def _unsubscribe(self, lane: str, variant: str, offer: Callable[[bytes], None]) -> None: ...


class InProcessMediaHub:
    """The memory that lanes of one process share: topic -> offer callables. ``deliver``
    hands raw payload bytes to every subscriber of a topic (it is the lane's network);
    ``tap`` adds a raw observer."""

    def __init__(self):
        self._lock = threading.Lock()
        self._subs: Dict[str, List[Callable[[bytes], None]]] = {}

    def add(self, topic: str, offer: Callable[[bytes], None]) -> None:
        with self._lock:
            self._subs.setdefault(topic, []).append(offer)

    tap = add

    def remove(self, topic: str, offer: Callable[[bytes], None]) -> None:
        with self._lock:
            offers = self._subs.get(topic, [])
            if offer in offers:
                offers.remove(offer)

    def deliver(self, topic: str, payload: bytes) -> int:
        with self._lock:
            offers = list(self._subs.get(topic, ()))
        for offer in offers:
            offer(bytes(payload))
        return len(offers)


@dataclasses.dataclass(frozen=True)
class InProcessMediaLaneOptions:
    """The optional settings of an ``InProcessMediaLane``: ``hub`` (the memory the lanes share;
    default a new one), ``link`` (a whole link declaration in place of the budget, for a test
    that needs a refusal or a shared clock), ``monotonic`` (default ``time.monotonic``) and
    ``beyond_home`` (the operator's mark that the link reaches beyond the home network: refused
    at start)."""
    hub: Optional[InProcessMediaHub] = None
    link: Optional[LinkDeclaration] = None
    monotonic: Optional[Callable[[], float]] = None
    beyond_home: bool = False


class InProcessMediaLane(MediaLaneTransport):
    """Lanes of one process connected through memory (an ``InProcessMediaHub``), built as
    ``InProcessMediaLane(media_bytes_per_s, clock)``. Its link is ``LINK_IN_PROCESS`` with
    ``carried_kinds`` {media} and the given ``media_bytes_per_s`` (required, no default; None
    is a declared unknown, refused at start). A test may give a whole ``link`` instead, in
    ``options`` (to see a refusal or a shared clock). It carries the same frame bytes as the
    MQTT lane."""

    def __init__(self, media_bytes_per_s=_NO_BUDGET, clock: Optional[Callable[[], float]] = None,
                 *, options: Optional[InProcessMediaLaneOptions] = None):
        options = options if options is not None else InProcessMediaLaneOptions()
        link = options.link
        if link is None:
            link = dataclasses.replace(
                LINK_IN_PROCESS, carried_kinds=frozenset({"media"}),
                media_bytes_per_s=require_budget(media_bytes_per_s, "InProcessMediaLane"))
        elif media_bytes_per_s is not _NO_BUDGET:
            raise ValueError("give InProcessMediaLane a media_bytes_per_s or a link, not both")
        super().__init__(link, clock=clock, monotonic=options.monotonic,
                         beyond_home=options.beyond_home)
        self.hub = options.hub if options.hub is not None else InProcessMediaHub()

    def _send(self, lane, variant, payload) -> bool:
        self.hub.deliver(media_topic(lane, variant), payload)
        return True

    def _subscribe(self, lane, variant, offer) -> None:
        self.hub.add(media_topic(lane, variant), offer)

    def _unsubscribe(self, lane, variant, offer) -> None:
        self.hub.remove(media_topic(lane, variant), offer)


__all__ = [
    "DEFAULT_NO_SIGNAL_AFTER_MS", "HEADER_LENGTH", "HEADER_VERSION", "ID_PATTERN",
    "HeldWallClock", "InProcessMediaHub", "InProcessMediaLane", "InProcessMediaLaneOptions",
    "MAGIC", "MalformedFrame", "MediaFrame", "MediaFrameParts", "MediaFrameTooLarge",
    "MediaLaneTransport",
    "MediaRouteRefused", "MediaSubscription", "MediaSubscriptionOptions", "check_id", "media_topic", "pack_frame",
    "present_at_to_ms", "require_budget", "require_media_link", "seq_newer", "unpack_frame",
]
