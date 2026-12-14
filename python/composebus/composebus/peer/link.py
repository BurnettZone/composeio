"""PeerLink: the edge side of the peer transport.

The edge always dials out: the link opens ONE outbound session to a PeerHub and
opens no listener. It plugs into the edge bus as a Transport, so read and write
both ride the one edge-initiated session.

  * Each edge publish is classified onto a substream: a STATE rides ``write``, a
    critical STATE ``crit``, an ACK ``ack``, an EVENT ``evt`` (only when its name
    matches ``up_patterns``; by default no event crosses upward). The frame
    carries the whole envelope, so the hub's bus sees the publisher's source,
    seq, gw, ttl_ms and present_at unchanged.
  * While the link is down the rule follows the message type: the latest value
    of each STATE name is kept, events are held (bounded, with an age limit),
    and a command or a critical write is refused at once: ``send`` returns
    False, a ``_bus/fault`` event with reason ``link-down`` is delivered to the
    edge bus, and ``refused_while_down`` rises (REQ-PEER-COMMAND-FAILS-FAST).
    The link delivers the fault as its own (``frame.own_fault_stamp``), so the
    bus stamps it ``<link peer_id>:`` with an empty detail, a form no frame from
    the hub has.
  * A data frame over the declared ``max_payload_bytes`` is refused before it
    is sent or kept (``send`` returns False, ``oversize_refused`` rises), and so
    is a held event that its replay mark takes over the limit at the reconnect.
  * On receive, a data frame is limited to ``max_payload_bytes`` and a control
    frame carrying the join index or a fetch result (``hello_ok``, ``subs_ok``,
    ``fetch_res``) to ``max_control_frame_bytes`` (16 MiB unless configured); a
    frame over its limit is counted in ``oversize_refused`` and closes the
    session.
  * On (re)connect: the handshake (auth, scope, version), the hub's scoped
    mirror index, then the state snapshot, then the held events in capture
    order marked ``data["replayed"] = True``, then live traffic. The mirror
    index is the hub's state at that moment, without the names that its bus would
    not send it live (one of scope LOCAL). It goes into this link's mirror, which
    ``resolve_state`` reads, and is NOT published on the edge's bus: that bus
    gets only what the hub's program publishes from then on. The mirror forgets
    nothing: a name that is declared LOCAL later keeps its last value there.
  * A frame from the hub is delivered onto the edge bus as the message it
    carries; the bus stamps ``arrived_via`` with this link's transport_id, which
    is its peer_id. The link writes no relayed mark and no source prefix.
  * ``fetch`` resolves a ``bus://`` / ``doc://`` body lazily over the session
    and caches it; ``resolve_state`` reads the mirror.
  * The reconnect loop backs off exponentially (``backoff_initial`` doubling to
    ``backoff_max``, with ``jitter``) and runs each attempt through a guarded
    tick, so no failure of one session ends the loop.

The link forwards critical traffic transparently: it never synthesizes an ack.
"""

from __future__ import annotations

import logging
import random
import socket
import threading
from typing import Callable

from composebus.peer import frame as F
from composebus.peer.buffer import OutageBuffer
from composebus.peer.mirror import MirrorIndex, Resolution
from composebus.tick import guarded_tick
from composebus.transport import (ActuationAllowMixin, BusMessage, MessageType,
                                  Transport, pattern_matches)
from composebus.transport_contract import (FarSide, TransportProfile,
                                           apply_link_time_relation)

logger = logging.getLogger("composebus.peer.link")


def _check_patterns(patterns, what: str) -> tuple:
    if isinstance(patterns, str):
        raise TypeError(f"{what} takes a sequence of namespace patterns, not a single "
                        f"string ({patterns!r})")
    out = []
    for p in patterns:
        if not isinstance(p, str) or not p:
            raise ValueError(f"{what} pattern must be a non-empty str, got {p!r}")
        out.append(p)
    return tuple(out)


def _check_positive(value, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        raise ValueError(f"{what} must be a positive number of seconds, got {value!r}")
    return float(value)


def _check_clock_shared(value):
    if value is not None and not isinstance(value, bool):
        raise ValueError(f"clock_shared must be True, False or None, got {value!r}")
    return value


class PeerLink(ActuationAllowMixin, Transport):
    """Edge-side peer: a Transport on the edge bus that opens exactly one
    outbound session to a PeerHub and never listens.

    ``actuation_allow`` is the operator's table (a list of namespace patterns,
    empty by default) that ``allows`` reads: the consent for a message arriving
    over this link to drive an actuator on the edge bus. The subscriptions,
    ``subscribe_pattern`` and ``up_patterns`` are data scope and event filters,
    never consent (REQ-PEER-ACTUATION-GUARD-CROSS-HOST).
    """

    kind = "peer-link"

    #: The link's own keyword options and their defaults (beside COMMON_OPTIONS).
    LINK_OPTIONS = {
        "up_patterns": None,
        "backoff_initial": 1.0,
        "backoff_max": 30.0,
        "jitter": 0.2,
        "connect_timeout": 2.0,
        "auto_reconnect": True,
    }

    def __init__(self, host: str, port: int, subscriptions: list[str],
                 auth_token: str = "", peer_id: str = "edge", **kwargs):
        """``PeerLink(host, port, subscriptions, auth_token="", peer_id="edge", *,
        up_patterns=None, backoff_initial=1.0, backoff_max=30.0, jitter=0.2,
        connect_timeout=2.0, auto_reconnect=True, clock_shared=None,
        actuation_allow=None, event_buffer_cap=1024, event_max_age_s=60,
        max_send_msgs_per_s=1000, max_receive_msgs_per_s=1000,
        max_control_frame_bytes=16 MiB)``. The options are keywords; any other keyword goes to the Transport base, which refuses one
        it does not know."""
        # A peer transport's transport_id is its peer_id, in full
        # (REQ-PEER-INGRESS-GW); one holding ':' is refused (REQ-PEER-HUB-SESSION-PEER-ID).
        F.check_peer_id(peer_id)
        opts = F.take_options(kwargs, {**self.LINK_OPTIONS, **F.COMMON_OPTIONS}, peer_id)
        super().__init__(transport_id=peer_id, **kwargs)
        self._init_actuation_allow(opts["actuation_allow"])
        self._configure(opts)
        self._host = host
        self._port = port
        self._subs = list(_check_patterns(subscriptions, "subscriptions"))
        self._auth_token = auth_token
        self.mirror = MirrorIndex(self._subs)
        self._init_session_state()
        self._init_counts()

    def _configure(self, opts: dict) -> None:
        """Validate and keep the options, and declare the link (LINK-PEER-JSON,
        REQ-PEER-LINK-DECLARATION): the bridge pole, the far side a full peer."""
        self._clock_shared = _check_clock_shared(opts["clock_shared"])
        self._event_max_age_s = _check_positive(opts["event_max_age_s"], "event_max_age_s")
        up = opts["up_patterns"]
        self._up_patterns = None if up is None else _check_patterns(up, "up_patterns")
        self._backoff_initial = opts["backoff_initial"]
        self._backoff_max = opts["backoff_max"]
        self._jitter = opts["jitter"]
        self._connect_timeout = opts["connect_timeout"]
        self._auto_reconnect = opts["auto_reconnect"]
        self._buffer = OutageBuffer(opts["event_buffer_cap"])
        self._max_control_frame_bytes = F.check_frame_limit(
            opts["max_control_frame_bytes"], "max_control_frame_bytes")
        self.profile = TransportProfile.bridge(
            far_side=FarSide.FULL_PEER,
            link=F.peer_link_declaration(
                clock_shared=self._clock_shared, max_hold_s=self._event_max_age_s,
                max_send_msgs_per_s=opts["max_send_msgs_per_s"],
                max_receive_msgs_per_s=opts["max_receive_msgs_per_s"]))

    def _init_session_state(self) -> None:
        self._conn: F.MuxConn | None = None
        self._connected = False
        self._send_lock = threading.Lock()
        self._bus = None
        self._all_subscribers: list[Callable[[BusMessage], None]] = []
        self._subscribers: dict[str, list] = {}
        self._fetch_waiters: dict[int, dict] = {}
        self._rid = 0
        self._subs_waiters: dict[int, threading.Event] = {}
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._auth_rejected = False
        self._closed = threading.Event()
        self._runner: threading.Thread | None = None
        self._delay = self._backoff_initial    # the reconnect loop's current backoff
        self._give_up = False                  # set by an attempt that must end the loop
        self._attempt_tick = None              # the guarded tick of the running loop
        self._far_peer_id = F.UNKNOWN_VERSION  # the hub's peer_id, once a hello_ok names it

    def _init_counts(self) -> None:
        self._count_lock = threading.Lock()
        self._sessions_made = 0
        self._reconnect_count = 0
        self._refused_while_down = 0
        self._malformed = 0
        self._present_at_degraded = 0
        self._version_refused = 0
        self._last_version_refusal: F.VersionRefusal | None = None
        self._session_failures = 0
        self._oversize_refused = 0

    # --- identity and configuration -----------------------------------------

    @property
    def peer_id(self) -> str:
        """This link's peer_id: also its transport_id on its bus."""
        return self.transport_id

    @property
    def up_patterns(self) -> tuple | None:
        """The patterns an edge EVENT must match to cross to the hub; None (the
        default) lets no event cross. STATE crosses as before."""
        return self._up_patterns

    @property
    def clock_shared(self) -> bool | None:
        return self._clock_shared

    @property
    def max_control_frame_bytes(self) -> int:
        """The receive limit of a control frame that carries the join index or a
        fetch result (hello_ok, subs_ok, fetch_res)."""
        return self._max_control_frame_bytes

    @property
    def event_max_age_s(self) -> float:
        """The consumer's event age limit on this link: a held event is refused
        at replay past the smaller of this and its namespace's limit."""
        return self._event_max_age_s

    def on_attach(self, bus) -> None:
        """Learn the bus this link is attached to, and warn for each wildcard of
        its actuation table that covers a protected name."""
        self._bus = bus
        super().on_attach(bus)

    # --- the pull-initiated posture -----------------------------------------

    def listening_sockets(self) -> list:
        """The edge peer opens NO listener. Always empty."""
        return []

    # --- counts (read-only) ---------------------------------------------------

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def auth_rejected(self) -> bool:
        return self._auth_rejected

    @property
    def reconnect_count(self) -> int:
        """Sessions re-established after the first (REQ-PEER-RECONNECT-COUNT)."""
        return self._reconnect_count

    @property
    def refused_while_down(self) -> int:
        """Commands and critical writes refused because the link was down."""
        return self._refused_while_down

    @property
    def malformed(self) -> int:
        """Frames dropped on arrival because their envelope broke a rule."""
        return self._malformed

    @property
    def present_at_degraded(self) -> int:
        """present_at values removed on arrival (clock_shared not True)."""
        return self._present_at_degraded

    @property
    def version_refused(self) -> int:
        """Handshakes refused for the far side's version, by either side."""
        return self._version_refused

    @property
    def last_version_refusal(self) -> F.VersionRefusal | None:
        """The last version refusal: (peer_id, their_version, reason, our_version)."""
        return self._last_version_refusal

    @property
    def session_failures(self) -> int:
        """Failures inside a session that the link logged and survived."""
        return self._session_failures

    @property
    def oversize_refused(self) -> int:
        """Frames refused for their length: on receive, over the limit of their
        kind (each closed the session), and on send, a data frame over the
        declared max_payload_bytes (never sent)."""
        return self._oversize_refused

    @property
    def events_dropped(self) -> int:
        """Events dropped past the buffer cap, and do-not-hold events dropped
        while down (REQ-PEER-EVENT-BUFFER-BOUND)."""
        return self._buffer.events_dropped

    @property
    def events_age_refused(self) -> int:
        """Held events refused at replay for their age (REQ-PEER-EVENT-AGE-LIMIT)."""
        return self._buffer.events_age_refused

    @property
    def tick_failures(self) -> int:
        """Failures of the reconnect loop's attempts (REQ-PEER-TICK-HELPER)."""
        tick = self._attempt_tick
        return tick.failures if tick is not None else 0

    def _bump(self, name: str, by: int = 1) -> None:
        with self._count_lock:
            setattr(self, name, getattr(self, name) + by)

    # --- Transport interface --------------------------------------------------

    def _up_allows(self, namespace: str) -> bool:
        patterns = self._up_patterns
        return bool(patterns) and any(pattern_matches(p, namespace) for p in patterns)

    def _event_limit(self, namespace: str) -> float:
        """The age limit of a held event: the smaller of the namespace's
        event_max_age_s and this link's (REQ-PEER-EVENT-AGE-LIMIT)."""
        limit = self._event_max_age_s
        ns = self._bus.get_namespace(namespace) if self._bus is not None else None
        ns_limit = getattr(ns, "event_max_age_s", None)
        if isinstance(ns_limit, (int, float)) and not isinstance(ns_limit, bool):
            limit = min(limit, float(ns_limit))
        return limit

    def send(self, msg: BusMessage) -> bool:
        """Send `msg` up the session, or keep it for the reconnect, by type.
        Returns True when it was sent or held, False when it was not carried
        (a type or name that does not cross, a message that came over this
        link, or one refused or dropped while the link is down)."""
        fr = self._frame_for(msg)
        if fr is None or self._refuse_oversize_send(fr, msg.namespace):
            return False
        with self._send_lock:
            conn = self._conn
            if self._connected and conn is not None and conn.send(fr):
                return True
            kept, fault = self._keep_while_down(msg, fr)
        if fault is not None:
            logger.info("peer link %r is down: %s on %r refused, not held",
                        self.transport_id, "critical write" if fault.data.get("cid")
                        is not None else "command", msg.namespace)
            self._deliver_local(fault)
        return kept

    def encoded_size(self, message: BusMessage) -> int:
        """The message's size in this link's encoding: the length of the body
        of the frame it rides (REQ-PEER-LINK-DECLARATION)."""
        fr = F.msg_to_frame(message)
        return super().encoded_size(message) if fr is None else F.frame_size(fr)

    def _refuse_oversize_send(self, fr: dict, namespace: str) -> bool:
        """True (counted and logged) when `fr` is a data frame over the declared
        max_payload_bytes: it is never sent, nor kept, to be cut off at the hub."""
        size = F.data_frame_over(fr, self.profile.link.max_payload_bytes)
        if size is None:
            return False
        self._bump("_oversize_refused")
        logger.warning("peer link %r: a %s frame of %d bytes on %r is over max_payload_bytes "
                       "%d; refused, not sent", self.transport_id, fr.get("ch"), size,
                       namespace, self.profile.link.max_payload_bytes)
        return True

    def _frame_for(self, msg: BusMessage) -> dict | None:
        """The frame `msg` rides up the session, or None when it does not cross:
        a message that came over this link (never back across the session it
        arrived on, REQ-PEER-NO-ECHO-ACROSS-SESSION), a type or name that is not
        carried, or an event whose name matches no up_pattern
        (REQ-PEER-EVENT-SUBSCRIPTION-SCOPE)."""
        arrived = msg.arrived_via or ""
        if arrived and arrived.partition(":")[0] == self.transport_id:
            return None
        fr = F.msg_to_frame(msg)
        if fr is None:
            return None
        if msg.type == MessageType.EVENT and not self._up_allows(msg.namespace):
            return None
        if fr["ch"] == F.CH_STATE:
            fr["ch"] = F.CH_WRITE            # edge->hub STATE is a write
        return fr

    def _keep_while_down(self, msg: BusMessage, fr: dict):
        """The outage rule for one message (send lock held): a command or a
        critical write is refused and gets a link-down fault; a do-not-hold
        message is dropped and counted; an event is held; a state is kept as
        its name's latest value; an ack is not held. Returns (kept, fault)."""
        is_event = msg.type == MessageType.EVENT
        if fr["ch"] == F.CH_CRIT or F.is_command(msg):
            self._bump("_refused_while_down")
            return False, F.link_down_fault(
                msg, self.transport_id,
                cid=fr.get("cid") if fr["ch"] == F.CH_CRIT else None)
        if not msg.hold:
            self._buffer.drop_unheld(is_event=is_event)
            return False, None
        if is_event:
            self._buffer.hold_event(fr, self._event_limit(msg.namespace))
            return True, None
        if fr["ch"] == F.CH_WRITE:
            self._buffer.hold_state(fr)
            return True, None
        return False, None                   # an ack is not held; the origin retries

    def subscribe(self, namespace: str, callback) -> None:
        self._subscribers.setdefault(namespace, []).append(callback)

    def subscribe_all(self, callback: Callable[[BusMessage], None]) -> None:
        self._all_subscribers.append(callback)

    def unsubscribe(self, namespace: str, callback) -> None:
        if namespace in self._subscribers:
            try:
                self._subscribers[namespace].remove(callback)
            except ValueError:
                pass

    def subscribe_pattern(self, pattern: str) -> None:
        """Widen the subscription scope at run time. On a live session the hub
        is told and this returns once it has applied the wider scope, so what is
        published after the call is delivered (or after `connect_timeout` with a
        warning); otherwise the next handshake carries it. The scope is data
        scope only: what may drive an actuator is `actuation_allow`."""
        if pattern in self._subs:
            return
        self._subs.append(pattern)
        self.mirror.set_subscriptions(self._subs)
        conn = self._conn
        if not (self._connected and conn is not None):
            return
        rid = self._next_rid()
        if conn.on_reader_thread():
            # Called from a delivery on this session (a subscriber widening its
            # scope): the reply is read by this very thread, so do not wait for it.
            conn.send({"ch": F.CH_SUBS, "rid": rid, "subs": list(self._subs)})
            return
        done = threading.Event()
        self._subs_waiters[rid] = done
        try:
            if conn.send({"ch": F.CH_SUBS, "rid": rid, "subs": list(self._subs)}):
                if not done.wait(self._connect_timeout):
                    logger.warning("peer link %r: the hub did not confirm the wider scope "
                                   "%r within %.1f s", self.transport_id, pattern,
                                   self._connect_timeout)
        finally:
            self._subs_waiters.pop(rid, None)

    def start(self) -> None:
        if self._runner is not None:
            return
        self._runner = threading.Thread(target=self._run, name="peer-link", daemon=True)
        self._runner.start()

    def stop(self) -> None:
        self._stop.set()
        conn = self._conn
        if conn is not None:
            conn.close()
        if self._runner is not None:
            self._runner.join(timeout=3.0)

    def wait_ready(self, timeout: float = 5.0) -> bool:
        """Block until the outbound session is up and the handshake completed."""
        return self._ready.wait(timeout) and self._connected

    # --- lazy fetch on resolve ------------------------------------------------

    def resolve_state(self, namespace: str) -> Resolution:
        return self.mirror.resolve_state(namespace)

    def fetch(self, uri: str, timeout: float = 2.0) -> Resolution:
        """Resolve a ``bus://`` / ``doc://`` body lazily.

        The first resolve triggers ONE upstream fetch and caches it; a second is
        served from cache with no upstream fetch; when the link is down a cached
        body is returned (last-known-good) and an uncached URI returns an
        explicit ``stale`` marker, never a fabricated empty value.
        """
        cached = self.mirror.cached_body(uri)
        if cached is not None:
            return Resolution(cached, "cached")
        conn = self._conn
        if not self._connected or conn is None:
            return Resolution(None, "stale")
        rid = self._next_rid()
        ev = threading.Event()
        waiter = {"ev": ev, "ok": False, "body": None}
        self._fetch_waiters[rid] = waiter
        conn.send({"ch": F.CH_FETCH_REQ, "rid": rid, "uri": uri})
        if not ev.wait(timeout):
            self._fetch_waiters.pop(rid, None)
            return Resolution(None, "unresolved")
        self._fetch_waiters.pop(rid, None)
        if not waiter["ok"] or waiter["body"] is None:
            return Resolution(None, "unresolved")
        body = F.unb64(waiter["body"])
        self.mirror.cache_body(uri, body)
        return Resolution(body, "fetched")

    def _next_rid(self) -> int:
        with self._count_lock:
            self._rid += 1
            return self._rid

    # --- session loop ---------------------------------------------------------

    def _run(self) -> None:
        """The reconnect loop. Each attempt (one connect, one session) runs through
        the one guarded tick (REQ-PEER-TICK-HELPER): an Exception in it is logged
        and counted in `tick_failures`, and the link tries again after the backoff."""
        self._delay = self._backoff_initial
        attempt = guarded_tick(self._attempt, name="peer-link")
        self._attempt_tick = attempt
        while not self._stop.is_set():
            self._give_up = False
            attempt()
            # One session, then end, however it ended: an attempt that raised
            # (the tick logged and swallowed it) never reaches the end of
            # `_attempt` where `_give_up` is worked out.
            if self._give_up or not self._auto_reconnect or self._stop.is_set():
                return
            self._sleep_backoff(self._delay)
            self._delay = min(self._delay * 2, self._backoff_max)

    def _attempt(self) -> None:
        """One connect and, when it is made, the session until it drops. Sets
        ``_give_up`` where the loop must end (stopped, auth rejected, no
        auto-reconnect)."""
        try:
            sock = socket.create_connection(
                (self._host, self._port), timeout=self._connect_timeout)
        except OSError:
            self._give_up = not self._auto_reconnect or self._stop.is_set()
            return
        self._closed.clear()
        self._ready.clear()
        conn = F.MuxConn(sock, self._on_frame, self._on_close, name="link",
                         on_error=self._on_session_error)
        # Limits by frame kind: the hub's hello_ok, subs_ok and fetch_res may carry
        # up to max_control_frame_bytes; every other frame max_payload_bytes.
        payload = self.profile.link.max_payload_bytes
        control = self._max_control_frame_bytes
        conn.set_receive_limit(max(payload, control), self._on_oversize,
                               lambda ch: F.receive_limit(ch, payload, control))
        self._conn = conn
        try:
            # connect_timeout bounds the connect and the handshake wait below, not
            # the session: start() takes it off the socket, so a quiet session stays.
            conn.start()
            conn.send({"ch": F.CH_HELLO, "token": self._auth_token,
                       "subs": list(self._subs), "peer_id": self.transport_id,
                       F.VERSION_KEY: F.PEER_VERSION,
                       "up_patterns": (None if self._up_patterns is None
                                       else list(self._up_patterns))})
            # Wait for the handshake's result (hello_ok / hello_reject) or a close.
            if self._ready.wait(self._connect_timeout) and self._connected:
                self._delay = self._backoff_initial  # reset on a good session
                self._closed.wait()                  # block until this session drops
            else:
                conn.close()
        except Exception:
            conn.close()                             # a half-made session is not left open
            raise                                    # to the guarded tick, which logs it
        finally:
            with self._send_lock:
                self._connected = False
                self._conn = None
        self._give_up = self._auth_rejected or not self._auto_reconnect or self._stop.is_set()

    def _sleep_backoff(self, delay: float) -> None:
        jitter = 1.0 + random.uniform(-self._jitter, self._jitter)
        self._stop.wait(max(0.0, delay * jitter))

    def _on_oversize(self, conn, length: int, limit: int) -> None:
        """The hub sent a frame longer than the limit of its kind: it was
        refused, and the session closes (the loop reconnects)."""
        self._bump("_oversize_refused")
        logger.warning("peer link %r: a received frame of %d bytes is over the limit of %d; "
                       "the session is closed", self.transport_id, length, limit)

    def _on_session_error(self, conn, exc: BaseException) -> None:
        """A failure inside the session: logged with its traceback and counted;
        the session goes on (REQ-PEER-SESSION-FAILURE-COUNT)."""
        self._bump("_session_failures")
        logger.error("peer link %r: failure inside the session (continuing): %r",
                     self.transport_id, exc, exc_info=exc)

    def _on_frame(self, conn, fr: dict) -> None:
        ch = fr.get("ch")
        if ch == F.CH_HELLO_OK:
            self._on_hello_ok(conn, fr)
        elif ch == F.CH_HELLO_REJECT:
            self._on_hello_reject(fr)
        elif not self._connected or conn is not self._conn:
            return                     # nothing is taken before a good handshake
        elif ch in F.MESSAGE_CHANNELS:
            self._deliver(fr)
        elif ch == F.CH_MIRROR_IDX:
            self.mirror.update(fr.get("ns"), fr.get("val"))
        elif ch == F.CH_SUBS_OK:
            self.mirror.load_index(fr.get("index") or {})
            done = self._subs_waiters.get(fr.get("rid"))
            if done is not None:
                done.set()
        elif ch == F.CH_FETCH_RES:
            w = self._fetch_waiters.get(fr.get("rid"))
            if w is not None:
                w["ok"] = fr.get("ok", False)
                w["body"] = fr.get("body")
                w["ev"].set()

    def _refuse_version(self, far_peer_id, their_version, *, refused_by_far: bool) -> None:
        refusal = F.VersionRefusal(str(far_peer_id or F.UNKNOWN_VERSION),
                                   F.describe_version(their_version), F.REJECT_VERSION,
                                   F.PEER_VERSION)
        with self._count_lock:
            self._version_refused += 1
            self._last_version_refusal = refusal
        logger.warning(
            "peer link %r: handshake with hub %r refused (%s), reason %s: our version %s, "
            "theirs %s; a segment upgrades together", self.transport_id, refusal.peer_id,
            "by the hub" if refused_by_far else "by this link", refusal.reason,
            refusal.our_version, refusal.their_version)

    def _on_hello_ok(self, conn, fr: dict) -> None:
        far = fr.get("peer_id") or F.UNKNOWN_VERSION
        theirs = fr.get(F.VERSION_KEY)
        if not F.version_accepted(theirs):
            # REQ-PEER-VERSION-IN-HANDSHAKE: no session with a 0.1.5 (or
            # version-less) hub; nothing is sent on it.
            self._refuse_version(far, theirs, refused_by_far=False)
            conn.close()
            return
        self._far_peer_id = far
        self.mirror.load_index(fr.get("index", {}))
        with self._send_lock:
            # The state snapshot, then the held events in capture order, then
            # live traffic (REQ-PEER-STATE-SNAPSHOT-ON-RECONNECT).
            states, events, refused = self._buffer.take()
            for frame in states + events:
                # A replay mark can take a held event over the limit.
                if not self._refuse_oversize_send(frame, frame.get("ns", "")):
                    conn.send(frame)
            self._connected = True
            with self._count_lock:
                self._sessions_made += 1
                if self._sessions_made > 1:
                    self._reconnect_count += 1
        if refused:
            logger.warning("peer link %r: %d held event(s) refused at replay for their age",
                           self.transport_id, refused)
        self._ready.set()

    def _on_hello_reject(self, fr: dict) -> None:
        reason = fr.get("reason")
        if reason == F.REJECT_VERSION:
            self._refuse_version(fr.get("peer_id"), fr.get(F.VERSION_KEY), refused_by_far=True)
        elif reason == F.REJECT_PEER_ID_IN_USE:
            logger.warning("peer link %r: the hub refused the session, a live session "
                           "already has this peer_id", self.transport_id)
        else:
            logger.warning("peer link %r: the hub refused the session (%s)",
                           self.transport_id, reason)
            self._auth_rejected = True
        self._connected = False
        self._ready.set()

    def _on_close(self, conn) -> None:
        if conn is not self._conn and self._conn is not None:
            return
        self._connected = False
        self._closed.set()
        self._ready.set()

    # --- dispatch onto the edge bus -------------------------------------------

    def _deliver_local(self, msg: BusMessage) -> None:
        for cb in list(self._all_subscribers):
            cb(msg)

    def _deliver(self, fr: dict) -> None:
        """Deliver the message a frame carries, as it was published: source,
        seq, gw, ttl_ms and every data key kept; present_at as the link's
        clock_shared allows (REQ-PEER-INGRESS-GW, REQ-PEER-LINK-DECLARATION).
        A frame whose envelope breaks a rule is dropped and counted."""
        try:
            msg = F.frame_to_msg(fr)
        except (KeyError, TypeError, ValueError) as exc:
            self._bump("_malformed")
            logger.warning("peer link %r: malformed %r frame dropped: %s",
                           self.transport_id, fr.get("ch"), exc)
            return
        if msg.type == MessageType.STATE:
            self.mirror.update(msg.namespace, msg.value)
        msg, removed = apply_link_time_relation(msg, self.profile.link)
        if removed:
            self._bump("_present_at_degraded")
        self._deliver_local(msg)
