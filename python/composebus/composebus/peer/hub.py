"""PeerHub: the master side of the peer transport.

The hub LISTENS (the master side is not the isolated zone, so it may accept);
an edge always DIALS OUT. The hub plugs into the master bus as a Transport, so:

  * every master publish arrives at ``hub.send`` and is fanned DOWN to each live
    session whose subscription scope matches it (STATE, EVENT and ACK; never
    ``_bus/time``);
  * a frame arriving from a session is delivered onto the master bus as the
    message it carries, through the wildcard subscriber the bus registered on
    this transport; the hub names the session's peer_id as the detail of the
    arrival stamp, so the bus stamps ``arrived_via = <hub peer_id>:<peer_id>``.

Sessions are keyed by the edge's peer_id: a hello whose peer_id is a live
session's is refused (``peer-id-in-use``), so ``arrived_via`` names exactly one
session (REQ-PEER-HUB-SESSION-PEER-ID). A hello from an edge older than 0.1.6,
or with no version, is refused (``peer-version-mismatch``,
REQ-PEER-VERSION-IN-HANDSHAKE).

While a known edge has no live session, the hub holds the events in its scope
(bounded, with an age limit) and replays them, marked, after the join index
when the edge comes back. An edge with no session for longer than the hold
limit is forgotten.

A command or a critical write is never held. With several edges, "sent while
the link is down" means that no live session whose scope covers the name can
carry it: only then does the hub fail it fast (``send`` returns False, one
``_bus/fault`` event of reason ``link-down``, ``refused_while_down`` rises),
whether the edges in scope are down, forgotten or were never connected
(REQ-PEER-CRITICAL-DURING-OUTAGE, REQ-PEER-COMMAND-FAILS-FAST). When a live
session in scope carries it, an edge in scope that is down gets no fault and
no hold, and is counted in ``dropped_while_down``: a fault there would report
a write that did actuate, and a caller retrying on it would actuate twice.

The hub forwards critical traffic transparently: it fans the ``crit`` frame down
and the returning ``ack`` back, and never synthesizes an ``ok``. ``inject_drop``
and ``sever_all`` model a dropped hop for tests.
"""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
from types import MappingProxyType
from typing import Any, Callable, Mapping

from composebus.bus import pattern_matches
from composebus.freshness import is_unknown
from composebus.peer import frame as F
from composebus.peer.buffer import OutageBuffer
from composebus.transport import (ActuationAllowMixin, BusMessage, MessageType,
                                  Transport)
from composebus.transport_contract import (FarSide, TransportProfile,
                                           apply_link_time_relation)

logger = logging.getLogger("composebus.peer.hub")

_normalise_patterns = ActuationAllowMixin._normalise_actuation_allow


def _check_positive(value, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        raise ValueError(f"{what} must be a positive number of seconds, got {value!r}")
    return float(value)


def _normalise_hub_table(table) -> Mapping[str, tuple]:
    """A hub's actuation table: a mapping from a session peer_id to that
    session's patterns (REQ-PEER-ACTUATION-GUARD-CROSS-HOST). None is empty."""
    if table is None:
        return MappingProxyType({})
    if not hasattr(table, "items"):
        raise TypeError("a PeerHub's actuation_allow is a mapping from a session peer_id "
                        f"to a list of patterns, got {type(table).__name__}")
    out = {}
    for peer_id, patterns in table.items():
        F.check_peer_id(peer_id)
        out[peer_id] = _normalise_patterns(patterns)
    return MappingProxyType(out)


class _PeerRecord:
    """What the hub knows of one edge, by peer_id, across its sessions."""

    def __init__(self, peer_id: str, cap: int):
        self.peer_id = peer_id
        self.subs: list[str] = []
        self.buffer = OutageBuffer(cap)
        self.sessions = 0
        self.down_since: float | None = None

    def matches(self, namespace: str) -> bool:
        return any(pattern_matches(p, namespace) for p in self.subs)


class _HubSession:
    """One accepted edge connection: the handshake, then the session's scope."""

    def __init__(self, hub: "PeerHub", sock):
        self.hub = hub
        self.conn = F.MuxConn(sock, self._on_frame, self._on_close, name="hub-sess",
                              on_error=hub._on_session_error)
        # The declared payload limit holds on receive, before the handshake too.
        self.conn.set_receive_limit(hub.profile.link.max_payload_bytes, hub._on_oversize)
        self.authed = False
        self.peer_id: str | None = None
        self.subs: list[str] = []
        self.up_patterns = None

    def start(self) -> None:
        self.conn.start()

    def matches(self, namespace: str) -> bool:
        for pat in self.subs:
            if pattern_matches(pat, namespace):
                return True
        return False

    def send(self, frame: dict) -> bool:
        return self.conn.send(frame)

    def _on_frame(self, conn, fr: dict) -> None:
        ch = fr.get("ch")
        if ch == F.CH_HELLO:
            self.hub._handle_hello(self, fr)
            return
        if not self.authed:
            return  # nothing before a good handshake
        if ch in F.MESSAGE_CHANNELS:
            # The session's peer_id rides a thread-local, so the dispatch takes
            # the frame alone and never reads a session id from the frame.
            self.hub._session_local.peer_id = self.peer_id
            try:
                self.hub._dispatch_incoming(fr)
            finally:
                self.hub._session_local.peer_id = None
        elif ch == F.CH_SUBS:
            self.hub._handle_subs(self, fr)
        elif ch == F.CH_FETCH_REQ:
            self._handle_fetch(fr)

    def _handle_fetch(self, fr: dict) -> None:
        rid = fr.get("rid")
        uri = fr.get("uri", "")
        body = None
        try:
            body = self.hub.resolver(uri) if self.hub.resolver else None
        except Exception as e:
            logger.debug(f"hub fetch failed for {uri}: {e}")
            body = None
        self.conn.send({
            "ch": F.CH_FETCH_RES, "rid": rid, "uri": uri,
            "ok": body is not None, "body": F.b64(body),
        })

    def _on_close(self, conn) -> None:
        self.hub._drop_session(self)


class PeerHub(Transport):
    """Master-side peer: a Transport on the master bus that accepts edge
    sessions and carries scoped bus traffic across the seam.

    ``actuation_allow`` is the operator's table: a mapping from a session's
    peer_id to the patterns that session may actuate on the master bus, empty by
    default. ``allows(name, peer_id)`` reads it for a live session only; what an
    edge declares in its hello (its scope, its up_patterns) is never consent.
    """

    kind = "peer-hub"

    def __init__(self, auth_token: str = "",
                 resolver: Callable[[str], bytes | None] | None = None,
                 host: str = "127.0.0.1", port: int = 0, peer_id: str = "hub", **kwargs):
        """``PeerHub(auth_token="", resolver=None, host="127.0.0.1", port=0,
        peer_id="hub", *, clock_shared=None, actuation_allow=None,
        event_buffer_cap=1024, event_max_age_s=60, max_send_msgs_per_s=1000,
        max_receive_msgs_per_s=1000)``. The options are keywords; any other keyword
        goes to the Transport base, which refuses one it does not know."""
        # A peer transport's transport_id is its peer_id, in full (REQ-PEER-INGRESS-GW).
        F.check_peer_id(peer_id)
        opts = F.take_options(kwargs, F.COMMON_OPTIONS, peer_id)
        super().__init__(transport_id=peer_id, **kwargs)
        self._configure(opts)
        self.auth_token = auth_token
        self.resolver = resolver
        self._host = host
        self._req_port = port
        self._port = port
        self._init_session_state()
        self._init_counts()

    def _configure(self, opts: dict) -> None:
        """Validate and keep the options, and declare the link (LINK-PEER-JSON,
        REQ-PEER-LINK-DECLARATION): the bridge pole, the far side a full peer."""
        clock_shared = opts["clock_shared"]
        if clock_shared is not None and not isinstance(clock_shared, bool):
            raise ValueError(f"clock_shared must be True, False or None, got {clock_shared!r}")
        self._clock_shared = clock_shared
        self._event_max_age_s = _check_positive(opts["event_max_age_s"], "event_max_age_s")
        self._event_buffer_cap = OutageBuffer(opts["event_buffer_cap"]).cap   # validated
        self._actuation_allow = _normalise_hub_table(opts["actuation_allow"])
        self.profile = TransportProfile.bridge(
            far_side=FarSide.FULL_PEER,
            link=F.peer_link_declaration(
                clock_shared=clock_shared, max_hold_s=self._event_max_age_s,
                max_send_msgs_per_s=opts["max_send_msgs_per_s"],
                max_receive_msgs_per_s=opts["max_receive_msgs_per_s"]))

    def _init_session_state(self) -> None:
        self._server: socket.socket | None = None
        self._sessions: list[_HubSession] = []
        self._peers: dict[str, _PeerRecord] = {}
        self._sess_lock = threading.RLock()
        self._session_local = threading.local()
        self._all_subscribers: list[Callable[[BusMessage], None]] = []
        self._running = False
        self._bus = None
        # Fault-injection state (a test hook).
        self._drop_channels: set[str] = set()
        self._drop_until: float = 0.0

    def _init_counts(self) -> None:
        self._count_lock = threading.Lock()
        self._malformed = 0
        self._present_at_degraded = 0
        self._version_refused = 0
        self._last_version_refusal: F.VersionRefusal | None = None
        self._session_failures = 0
        self._events_dropped = 0
        self._events_age_refused = 0
        self._refused_while_down = 0
        self._dropped_while_down = 0
        self._oversize_refused = 0

    # --- identity, table and binding -----------------------------------------

    @property
    def peer_id(self) -> str:
        """This hub's peer_id: also its transport_id on its bus."""
        return self.transport_id

    @property
    def clock_shared(self) -> bool | None:
        return self._clock_shared

    @property
    def event_max_age_s(self) -> float:
        return self._event_max_age_s

    @property
    def actuation_allow(self) -> Mapping[str, tuple]:
        """The operator's table, read-only: session peer_id -> patterns."""
        return self._actuation_allow

    def set_actuation_allow(self, table) -> None:
        """Replace the whole table in one step (the operator API). Takes effect at
        the next call of `allows`."""
        self._actuation_allow = _normalise_hub_table(table)

    def allows(self, name: str, peer_id: str | None = None) -> bool:
        """True when `peer_id` names a live session and a pattern the table holds
        for it matches `name`; False for no peer_id, a session that is not live,
        or a peer_id with no entry."""
        if peer_id is None or not self.has_session(peer_id):
            return False
        patterns = self._actuation_allow.get(peer_id, ())
        return any(pattern_matches(p, name) for p in patterns)

    def has_session(self, peer_id: str | None) -> bool:
        """True when a live session has this peer_id."""
        if peer_id is None:
            return False
        with self._sess_lock:
            return any(s.authed and s.peer_id == peer_id and s.conn.alive
                       for s in self._sessions)

    def bind_bus(self, bus) -> None:
        """Give the hub read access to the master bus for the join index (the
        current values of scoped namespaces)."""
        self._bus = bus

    def on_attach(self, bus) -> None:
        """Learn the bus (unless one is bound), and warn for each wildcard of the
        table that covers a protected name (REQ-ACTUATION-ALLOW-AT-ATTACH)."""
        if self._bus is None:
            self._bus = bus
        protected = sorted(bus.attachments().protected)
        for peer_id, patterns in self._actuation_allow.items():
            for pattern in patterns:
                if not (pattern == "*" or pattern.endswith("/*")):
                    continue
                for name in protected:
                    if pattern_matches(pattern, name):
                        logger.warning(
                            "transport %r: actuation_allow wildcard %r of session %r covers "
                            "the protected name %r on bus %r; every name under it is "
                            "consented for actuation through that session",
                            self.transport_id, pattern, peer_id, name,
                            getattr(bus, "bus_id", "?"))

    @property
    def port(self) -> int:
        return self._port

    # --- counts (read-only) ----------------------------------------------------

    @property
    def is_connected(self) -> bool:
        """True while at least one session is live."""
        return self.session_count > 0

    @property
    def session_count(self) -> int:
        """Live sessions (handshake completed)."""
        with self._sess_lock:
            return sum(1 for s in self._sessions if s.authed and s.conn.alive)

    @property
    def malformed(self) -> int:
        return self._malformed

    @property
    def present_at_degraded(self) -> int:
        return self._present_at_degraded

    @property
    def version_refused(self) -> int:
        return self._version_refused

    @property
    def last_version_refusal(self) -> F.VersionRefusal | None:
        return self._last_version_refusal

    @property
    def session_failures(self) -> int:
        return self._session_failures

    @property
    def events_dropped(self) -> int:
        return self._events_dropped

    @property
    def events_age_refused(self) -> int:
        return self._events_age_refused

    @property
    def refused_while_down(self) -> int:
        """Commands and critical writes failed fast because no live session in
        their scope could carry them."""
        return self._refused_while_down

    @property
    def dropped_while_down(self) -> int:
        """Commands and critical writes not held for an edge in scope that was
        down, because a live session in scope carried them: one per down edge."""
        return self._dropped_while_down

    @property
    def oversize_refused(self) -> int:
        """Frames refused on receive for a length over the declared
        max_payload_bytes; each closed its session."""
        return self._oversize_refused

    def _bump(self, name: str, by: int = 1) -> None:
        if by:
            with self._count_lock:
                setattr(self, name, getattr(self, name) + by)

    # --- fault injection (test hooks) ------------------------------------------

    def inject_drop(self, channels: set[str], seconds: float) -> None:
        """Drop frames on the named substreams for a window: a hop that loses
        (for example) the returning ack mid-flight."""
        self._drop_channels = set(channels)
        self._drop_until = time.monotonic() + seconds

    def clear_drop(self) -> None:
        self._drop_channels = set()
        self._drop_until = 0.0

    def sever_all(self) -> None:
        """Close every session: a full link sever."""
        with self._sess_lock:
            sessions = list(self._sessions)
        for s in sessions:
            s.conn.close()

    def _dropping(self, ch: str) -> bool:
        if not self._drop_channels:
            return False
        if time.monotonic() >= self._drop_until:
            self.clear_drop()
            return False
        return ch in self._drop_channels

    # --- Transport interface ----------------------------------------------------

    def _event_limit(self, namespace: str) -> float:
        limit = self._event_max_age_s
        ns = self._bus.get_namespace(namespace) if self._bus is not None else None
        ns_limit = getattr(ns, "event_max_age_s", None)
        if isinstance(ns_limit, (int, float)) and not isinstance(ns_limit, bool):
            limit = min(limit, float(ns_limit))
        return limit

    def _forget_stale_peers(self, now: float) -> None:
        """Forget an edge whose session has been gone longer than the hold
        limit (the largest event age limit): from then on nothing is held for
        it and nothing sent to it is refused in its name. Its held events are
        counted: refused for their age, or dropped if still inside it. Lock held."""
        for peer_id, rec in list(self._peers.items()):
            if rec.down_since is not None and now - rec.down_since > self._event_max_age_s:
                _, young, refused = rec.buffer.take()
                self._bump("_events_age_refused", refused)
                self._bump("_events_dropped", len(young))
                del self._peers[peer_id]

    def send(self, msg: BusMessage) -> bool:
        """Fan `msg` down to each live session whose scope matches it. For an edge
        in scope with no live session, hold an event; a command or a critical
        write is never held, and fails fast with a `link-down` fault when no live
        session in scope carried it. Returns False for a fail-fast, otherwise True
        when every live session in scope took it and every event was held."""
        # Never back across a session the message arrived on, nor to another
        # session of this hub (REQ-PEER-NO-ECHO-ACROSS-SESSION).
        arrived = msg.arrived_via or ""
        if arrived and arrived.partition(":")[0] == self.transport_id:
            return False
        fr = F.msg_to_frame(msg)
        if fr is None or self._dropping(fr.get("ch")):
            return False  # not carried, or lost on the hop (fault injection)
        fault = None
        with self._sess_lock:
            live, carried, ok = self._fan_out(fr, msg.namespace)
            self._forget_stale_peers(time.monotonic())
            if fr["ch"] == F.CH_CRIT or F.is_command(msg):
                fault = self._fail_fast_unless_carried(msg, fr, live, carried)
            else:
                ok = self._hold_for_down_peers(msg, fr, live) and ok
        if fault is None:
            return ok
        logger.info("peer hub %r: no live session in scope of %r; %s refused, not held",
                    self.transport_id, msg.namespace,
                    "critical write" if "cid" in fault.data else "command")
        self._deliver_local(fault)
        return False

    def _fan_out(self, fr: dict, namespace: str) -> tuple[set, int, bool]:
        """Send `fr` to each live session in scope. Returns (the live peer_ids,
        how many sessions in scope took it, whether every one did). Lock held."""
        live: set[str] = set()
        carried = 0
        ok = True
        for s in self._sessions:
            if not s.authed:
                continue
            live.add(s.peer_id)
            if not s.matches(namespace):
                continue
            if s.send(fr):
                carried += 1
            else:
                ok = False
        return live, carried, ok

    def _down_in_scope(self, namespace: str, live: set) -> list[str]:
        """The known edges whose scope covers `namespace` and that have no live
        session, sorted. Lock held."""
        return sorted(peer_id for peer_id, rec in self._peers.items()
                      if peer_id not in live and rec.matches(namespace))

    def _fail_fast_unless_carried(self, msg: BusMessage, fr: dict, live: set,
                                  carried: int) -> BusMessage | None:
        """The outage rule for a command or a critical write. Carried by a live
        session in scope: each down edge in scope is counted in
        dropped_while_down, and nothing is faulted or held. Carried by none: the
        one link-down fault to deliver (naming the down edge when exactly one is
        in scope), and refused_while_down rises. Lock held."""
        down = self._down_in_scope(msg.namespace, live)
        if carried:
            self._bump("_dropped_while_down", len(down))
            return None
        self._bump("_refused_while_down")
        return F.link_down_fault(
            msg, self.transport_id, peer_id=down[0] if len(down) == 1 else None,
            cid=fr.get("cid") if fr["ch"] == F.CH_CRIT else None)

    def _hold_for_down_peers(self, msg: BusMessage, fr: dict, live: set) -> bool:
        """The outage rule for an event, a state or an ack, for each known edge
        in scope with no live session: an event is held (or dropped and counted
        when do-not-hold); a state is covered by the join index at reconnect; an
        ack is not held. Returns whether nothing was dropped. Lock held."""
        if msg.type != MessageType.EVENT:
            return True
        ok = True
        for peer_id in self._down_in_scope(msg.namespace, live):
            ok = self._hold_event_for(self._peers[peer_id], msg, fr) and ok
        return ok

    def _hold_event_for(self, rec: _PeerRecord, msg: BusMessage, fr: dict) -> bool:
        """Hold an event for an edge that is down; a do-not-hold event is dropped
        and counted instead (returns False). Lock held."""
        if msg.hold:
            self._bump("_events_dropped",
                       rec.buffer.hold_event(fr, self._event_limit(msg.namespace)))
            return True
        rec.buffer.drop_unheld(is_event=True)
        self._bump("_events_dropped")
        return False

    def subscribe(self, namespace: str, callback) -> None:
        return None

    def subscribe_all(self, callback: Callable[[BusMessage], None]) -> None:
        self._all_subscribers.append(callback)

    def unsubscribe(self, namespace: str, callback) -> None:
        return None

    def start(self) -> None:
        if self._running:
            return
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self._host, self._req_port))
        srv.listen(8)
        self._port = srv.getsockname()[1]
        self._server = srv
        self._running = True
        threading.Thread(target=self._accept_loop, name="hub-accept",
                         daemon=True).start()
        logger.info(f"PeerHub listening on {self._host}:{self._port}")

    def stop(self) -> None:
        self._running = False
        if self._server is not None:
            try:
                self._server.close()
            except OSError:
                pass
            self._server = None
        self.sever_all()

    # --- sessions -----------------------------------------------------------------

    def _accept_loop(self) -> None:
        while self._running and self._server is not None:
            try:
                sock, _ = self._server.accept()
            except OSError:
                break
            sess = _HubSession(self, sock)
            with self._sess_lock:
                self._sessions.append(sess)
            sess.start()

    def _reject(self, sess: _HubSession, reason: str, **extra) -> None:
        sess.authed = False
        sess.conn.send({"ch": F.CH_HELLO_REJECT, "reason": reason,
                        "peer_id": self.transport_id, **extra})
        sess.conn.drain_and_close()  # flush the reject, THEN close

    def _handle_hello(self, sess: _HubSession, fr: dict) -> None:
        token = fr.get("token", "")
        if self.auth_token and token != self.auth_token:
            # Reject at connect: NO partial sync, NO mirror.
            logger.warning("hub: peer rejected: auth token mismatch")
            self._reject(sess, F.REJECT_AUTH)
            return
        peer_id = fr.get("peer_id")
        theirs = fr.get(F.VERSION_KEY)
        if not F.version_accepted(theirs):
            refusal = F.VersionRefusal(str(peer_id or F.UNKNOWN_VERSION),
                                       F.describe_version(theirs), F.REJECT_VERSION,
                                       F.PEER_VERSION)
            with self._count_lock:
                self._version_refused += 1
                self._last_version_refusal = refusal
            logger.warning(
                "hub %r: edge %r refused at the handshake, reason %s: our version %s, theirs "
                "%s; a segment upgrades together", self.transport_id, refusal.peer_id,
                refusal.reason, refusal.our_version, refusal.their_version)
            self._reject(sess, F.REJECT_VERSION, **{F.VERSION_KEY: F.PEER_VERSION})
            return
        try:
            F.check_peer_id(peer_id)
        except ValueError as exc:
            logger.warning("hub %r: edge refused at the handshake: %s", self.transport_id, exc)
            self._reject(sess, F.REJECT_BAD_PEER_ID)
            return
        subs = fr.get("subs", [])
        if not isinstance(subs, list) or not all(isinstance(p, str) for p in subs):
            subs = []
        with self._sess_lock:
            if any(s is not sess and s.authed and s.peer_id == peer_id and s.conn.alive
                   for s in self._sessions):
                logger.warning("hub %r: a second session for the live peer_id %r refused "
                               "(peer-id-in-use); the live session is kept",
                               self.transport_id, peer_id)
                self._reject(sess, F.REJECT_PEER_ID_IN_USE)
                return
            sess.peer_id = peer_id
            sess.subs = list(subs)
            sess.up_patterns = fr.get("up_patterns")
            rec = self._peers.get(peer_id)
            if rec is None:
                rec = self._peers[peer_id] = _PeerRecord(peer_id, self._event_buffer_cap)
            rec.subs = list(subs)
            rec.down_since = None
            rec.sessions += 1
            # The join index, then the events held for this edge, marked, then
            # live traffic (REQ-PEER-STATE-SNAPSHOT-ON-RECONNECT). Under the lock,
            # so no send interleaves.
            sess.conn.send({"ch": F.CH_HELLO_OK, "index": self._scoped_index(sess.subs),
                            F.VERSION_KEY: F.PEER_VERSION, "peer_id": self.transport_id})
            _, events, refused = rec.buffer.take()
            for frame in events:
                if sess.matches(frame.get("ns", "")):
                    sess.conn.send(frame)
            sess.authed = True
        self._bump("_events_age_refused", refused)
        logger.info(f"hub: peer {peer_id!r} authed, scope={sess.subs}")

    def _handle_subs(self, sess: _HubSession, fr: dict) -> None:
        """An edge widened its scope (`PeerLink.subscribe_pattern`): apply it to
        the session, then confirm with the index of the names now in scope."""
        subs = fr.get("subs")
        if not isinstance(subs, list) or not all(isinstance(p, str) for p in subs):
            return
        with self._sess_lock:
            sess.subs = list(subs)
            rec = self._peers.get(sess.peer_id)
            if rec is not None:
                rec.subs = list(subs)
            sess.conn.send({"ch": F.CH_SUBS_OK, "rid": fr.get("rid"),
                            "index": self._scoped_index(sess.subs)})

    def _drop_session(self, sess: _HubSession) -> None:
        with self._sess_lock:
            if sess in self._sessions:
                self._sessions.remove(sess)
            if sess.authed:
                rec = self._peers.get(sess.peer_id)
                if rec is not None:
                    rec.down_since = time.monotonic()

    def _on_oversize(self, conn, length: int) -> None:
        """A session sent a frame longer than the declared max_payload_bytes: it
        was refused unread, and the session closes."""
        self._bump("_oversize_refused")
        logger.warning("peer hub %r: a frame of %d bytes is over max_payload_bytes %d; "
                       "the session is closed", self.transport_id, length,
                       self.profile.link.max_payload_bytes)

    def _on_session_error(self, conn, exc: BaseException) -> None:
        """A failure inside one session: logged with its traceback and counted;
        the session and the hub go on (REQ-PEER-SESSION-FAILURE-COUNT)."""
        self._bump("_session_failures")
        logger.error("peer hub %r: failure inside a session (continuing): %r",
                     self.transport_id, exc, exc_info=exc)

    def _scoped_index(self, subs: list[str]) -> dict[str, Any]:
        if self._bus is None:
            return {}
        index: dict[str, Any] = {}
        for ns_name, ns_obj in self._bus.namespaces.items():
            if ns_name == "_bus/time" or ns_obj.command:
                continue    # a COMMAND is never handed to a joining peer
            if not any(pattern_matches(pat, ns_name) for pat in subs):
                continue
            value = ns_obj.value
            # A value that is not knowable now (the freshness UNKNOWN) is left
            # out, so the edge's mirror reads the name unresolved; a value JSON
            # cannot carry is left out too, rather than end the session.
            if is_unknown(value):
                continue
            try:
                json.dumps(value)
            except (TypeError, ValueError):
                logger.debug("hub %r: %r left out of the join index: its value is not JSON",
                             self.transport_id, ns_name)
                continue
            index[ns_name] = value
        return index

    # --- dispatch onto the master bus -----------------------------------------------

    def _deliver_local(self, msg: BusMessage) -> None:
        for cb in list(self._all_subscribers):
            cb(msg)

    def _dispatch_incoming(self, fr: dict) -> None:
        """Deliver the message an edge frame carries onto the master bus, as it
        was published (source, seq, gw, ttl_ms and every data key kept;
        present_at as the link's clock_shared allows), naming the session's
        peer_id for the arrival stamp. A frame whose envelope breaks a rule is
        dropped and counted (REQ-PEER-INGRESS-GW)."""
        peer_id = getattr(self._session_local, "peer_id", None)
        try:
            msg = F.frame_to_msg(fr)
        except (KeyError, TypeError, ValueError) as exc:
            self._bump("_malformed")
            logger.warning("peer hub %r: malformed %r frame from %r dropped: %s",
                           self.transport_id, fr.get("ch"), peer_id, exc)
            return
        msg, removed = apply_link_time_relation(msg, self.profile.link)
        if removed:
            self._bump("_present_at_degraded")
        # The bus stamps `<transport_id>:<detail>`, keeping what follows the ':'.
        msg.arrived_via = f"{self.transport_id}:{peer_id}" if peer_id else ""
        for cb in list(self._all_subscribers):
            try:
                cb(msg)
            except Exception as exc:  # noqa: BLE001 - one subscriber must not end the session
                self._on_session_error(None, exc)
