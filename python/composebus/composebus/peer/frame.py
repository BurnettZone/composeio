"""Peer wire framing and the multiplexed, backpressure-isolated connection.

Every kind of traffic between two peers (read, write, mirror sync, body fetch,
critical write and its ack, events) rides ONE session, as framed substreams
told apart by the ``ch`` field. The substreams are independently
backpressured: one writer thread drains a HIGH-priority queue (handshake,
critical writes, acks) before a LOW-priority queue (state, events, fetch
bodies), so a large ``fetch_res`` body cannot starve a ``crit`` frame.

Framing is a 4-byte big-endian length followed by a JSON body. The receive
limit depends on the frame's kind. A DATA frame (``state``, ``evt``,
``write``, ``crit``, ``ack``) is limited to the link's declared
``max_payload_bytes``; a CONTROL frame that carries the join index or a fetch
result (``hello_ok``, ``subs_ok``, ``fetch_res``) to ``max_control_frame_bytes``
(16 MiB unless configured); any other frame, the ``hello`` included, to
``max_payload_bytes``. A reader refuses a frame whose length is over the
largest limit of the kinds it takes from the length alone, before it reads or
allocates the body; a frame read whole that is over its own kind's limit is
refused too. Either way the frame is counted and the session closes. A sender
refuses a data frame over ``max_payload_bytes`` before it is queued, so no
frame is sent to be cut off at the far end. A frame that
carries a bus message holds the message's envelope beside ``ch``: the keys
``BusMessage.to_json`` writes (``ns``, ``type``, ``src``, ``ts``, ``scope``,
``seq``, ``val``, ``evt``, ``data``, ``gw``, ``ttl_ms``, ``present_at``), and
``cid`` on a ``crit`` or ``ack`` frame. The receiving side rebuilds the message
with ``BusMessage.from_json``, so source, seq, gw, ttl_ms, present_at and every
data key cross unchanged (REQ-PEER-INGRESS-GW, REQ-PEER-FRAME-CARRIES-TTL).
"""

from __future__ import annotations

import base64
import json
import logging
import socket
import struct
import threading
import time
from collections import deque
from typing import Callable, NamedTuple

from composebus import __version__ as _COMPOSEBUS_VERSION
from composebus.transport import BusMessage, MessageType
from composebus.transport_contract import LinkDeclaration

logger = logging.getLogger("composebus.peer.frame")

# Substreams carried on the one channel.
CH_HELLO = "hello"
CH_HELLO_OK = "hello_ok"
CH_HELLO_REJECT = "hello_reject"
CH_STATE = "state"
CH_CRIT = "crit"
CH_ACK = "ack"
CH_WRITE = "write"
CH_EVT = "evt"
CH_MIRROR_IDX = "mirror_idx"
CH_FETCH_REQ = "fetch_req"
CH_FETCH_RES = "fetch_res"
#: An edge widens its subscription scope on a live session, and the hub answers
#: once it applies it (REQ-PEER-ACTUATION-GUARD-CROSS-HOST, subscribe_pattern).
CH_SUBS = "subs"
CH_SUBS_OK = "subs_ok"

#: The channels that carry a bus message: the DATA frames, limited to the
#: declared max_payload_bytes on send and on receive.
MESSAGE_CHANNELS = frozenset({CH_STATE, CH_WRITE, CH_CRIT, CH_ACK, CH_EVT})
#: The CONTROL frames that carry the join index or a fetch result, limited on
#: receive to max_control_frame_bytes.
LARGE_CONTROL_CHANNELS = frozenset({CH_HELLO_OK, CH_SUBS_OK, CH_FETCH_RES})
#: The default max_control_frame_bytes: 16 MiB.
DEFAULT_MAX_CONTROL_FRAME_BYTES = 16 * 1024 * 1024

_HIGH = {CH_HELLO, CH_HELLO_OK, CH_HELLO_REJECT, CH_CRIT, CH_ACK}

#: The frame keys that are framing, not envelope.
_FRAMING_KEYS = ("ch", "cid")


# --------------------------------------------------------------------------- #
# The handshake (REQ-PEER-VERSION-IN-HANDSHAKE, REQ-PEER-HUB-SESSION-PEER-ID).
# --------------------------------------------------------------------------- #

#: The key of hello, hello_ok and a version refusal's hello_reject that
#: carries the sender's composebus version.
VERSION_KEY = "version"
#: This peer's composebus version, as hello and hello_ok carry it.
PEER_VERSION = _COMPOSEBUS_VERSION
#: The oldest version this peer meets: 0.1.6 is the first with the event
#: channel and a frame that keeps gw. There is no 0.1.5 mode.
MIN_PEER_VERSION = (0, 1, 6)
#: What a refusal reports for a far side that sent no version.
UNKNOWN_VERSION = "unknown"

#: hello_reject reasons.
REJECT_AUTH = "auth"
REJECT_VERSION = "peer-version-mismatch"
REJECT_PEER_ID_IN_USE = "peer-id-in-use"
REJECT_BAD_PEER_ID = "bad-peer-id"
REJECT_BAD_SUBS = "bad-subs"


class VersionRefusal(NamedTuple):
    """The last handshake refused for its version: the far peer's id (or
    "unknown"), the version it sent (or "unknown"), the reason, and this
    peer's own version."""

    peer_id: str
    their_version: str
    reason: str
    our_version: str


def _parse_version(value) -> tuple[int, ...] | None:
    if not isinstance(value, str) or not value:
        return None
    parts = []
    for piece in value.split(".")[:3]:
        digits = ""
        for ch in piece:
            if not ch.isdigit():
                break
            digits += ch
        if not digits:
            return None
        parts.append(int(digits))
    return tuple(parts) if len(parts) == 3 else None


def version_accepted(value) -> bool:
    """True when `value`, the far side's version, is one this peer meets: a
    version string of 0.1.6 or later. A missing or unreadable version and
    0.1.5 are refused (a mixed segment would lose gw and events silently)."""
    parsed = _parse_version(value)
    return parsed is not None and parsed >= MIN_PEER_VERSION


def describe_version(value) -> str:
    """The far side's version as a refusal reports it: "unknown" when absent."""
    return UNKNOWN_VERSION if value is None or value == "" else str(value)


def check_peer_id(peer_id) -> str:
    """A peer_id: a non-empty str with no `:`. A peer transport's transport_id is
    its peer_id, and arrived_via uses `:` between a transport id and a session's
    peer_id (REQ-PEER-HUB-SESSION-PEER-ID). Raises ValueError naming the id."""
    if not isinstance(peer_id, str) or not peer_id:
        raise ValueError(f"peer_id must be a non-empty str, got {peer_id!r}")
    if ":" in peer_id:
        raise ValueError(
            f"peer_id {peer_id!r} contains ':'; a peer transport's transport_id is its "
            f"peer_id, and arrived_via reserves ':' to separate a transport id from a "
            f"session's peer_id")
    return peer_id


#: The keyword options both peer transports take, with their defaults
#: (REQ-PEER-LINK-DECLARATION, REQ-PEER-EVENT-BUFFER-BOUND, REQ-PEER-EVENT-AGE-LIMIT,
#: REQ-PEER-ACTUATION-GUARD-CROSS-HOST).
COMMON_OPTIONS = {
    "clock_shared": None,
    "actuation_allow": None,
    "event_buffer_cap": 1024,
    "event_max_age_s": 60.0,
    "max_send_msgs_per_s": 1000,
    "max_receive_msgs_per_s": 1000,
    "max_control_frame_bytes": DEFAULT_MAX_CONTROL_FRAME_BYTES,
}


def check_frame_limit(value, what: str) -> int:
    """A frame size limit: a positive int of bytes. Raises ValueError naming it."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{what} must be a positive int of bytes, got {value!r}")
    return value


def receive_limit(ch, max_payload_bytes: int, max_control_frame_bytes: int) -> int:
    """The receive limit of a frame of kind `ch`: max_control_frame_bytes for a
    control frame that carries the join index or a fetch result, and
    max_payload_bytes for every other frame (a data frame, a hello, any other
    control frame)."""
    if ch in LARGE_CONTROL_CHANNELS:
        return max_control_frame_bytes
    return max_payload_bytes


def take_options(kwargs: dict, defaults: dict, peer_id: str) -> dict:
    """Take a peer transport's own keyword options out of `kwargs` (with their
    defaults) and return them; what is left in `kwargs` is for the Transport base.
    A `transport_id` keyword is taken too: a peer transport's transport_id is its
    peer_id (REQ-PEER-INGRESS-GW), so any other value raises ValueError."""
    opts = {k: kwargs.pop(k, v) for k, v in defaults.items()}
    tid = kwargs.pop("transport_id", peer_id)
    if tid != peer_id:
        raise ValueError(f"a peer transport's transport_id is its peer_id ({peer_id!r}), "
                         f"got transport_id={tid!r}")
    return opts


def peer_link_declaration(*, clock_shared=None, max_hold_s=60.0,
                          max_send_msgs_per_s=1000, max_receive_msgs_per_s=1000
                          ) -> LinkDeclaration:
    """The peer link's declaration, LINK-PEER-JSON (REQ-PEER-LINK-DECLARATION):
    a 65536-byte payload cap, 1000 messages a second each way unless configured,
    ordered and lossy across an outage, retains state (the hub mirror and the
    reconnect snapshot), carries identity, source, seq, gw and present_at,
    replays events after an outage, carries state, event, command and ack, holds
    an event at most `max_hold_s`, and the time relation the operator declares
    in `clock_shared` (None, unknown, by default)."""
    return LinkDeclaration(
        max_payload_bytes=65536,
        max_send_msgs_per_s=max_send_msgs_per_s,
        max_receive_msgs_per_s=max_receive_msgs_per_s,
        ordered=True,
        lossy=True,
        retains_state=True,
        typical_latency_ms=None,
        carries_identity=True,
        carries_source=True,
        carries_seq=True,
        carries_present_at=True,
        carries_gw=True,
        replays_after_outage=frozenset({"event"}),
        carried_kinds=frozenset({"state", "event", "command", "ack"}),
        max_hold_s=max_hold_s,
        clock_shared=clock_shared,
    )


def own_fault_stamp(transport_id: str) -> str:
    """The arrival stamp of a fault a transport delivers about ITSELF:
    ``<transport_id>:`` with an EMPTY detail. No wire arrival has this form: a
    link's arrival is stamped ``<transport_id>``, and a hub session's
    ``<transport_id>:<peer_id>`` with a non-empty peer_id. So a fault that
    crossed a link never carries it, whatever its data says."""
    return f"{transport_id}:"


def link_down_fault(msg: BusMessage, transport_id: str, *, peer_id: str | None = None,
                    cid=None) -> BusMessage:
    """The `_bus/fault` event a peer transport delivers to its own bus when it
    refuses a command or a critical write because the link is down
    (REQ-PEER-COMMAND-FAILS-FAST): reason link-down, the namespace, the
    publisher's source, the transport, the far peer when known, and the cid of
    a critical write. It is marked as the transport's own fault: it supplies
    ``:`` with an empty detail, so the bus stamps it ``own_fault_stamp``."""
    data = {"reason": "link-down", "namespace": msg.namespace, "source": msg.source,
            "transport": transport_id}
    if peer_id is not None:
        data["peer_id"] = peer_id
    if cid is not None:
        data["cid"] = cid
    return BusMessage(namespace="_bus/fault", type=MessageType.EVENT, event_type="fault",
                      source=transport_id, data=data,
                      arrived_via=own_fault_stamp(transport_id))


def b64(data: bytes | None) -> str | None:
    return None if data is None else base64.b64encode(data).decode("ascii")


def unb64(s: str | None) -> bytes | None:
    return None if s is None else base64.b64decode(s.encode("ascii"))


def is_critical(msg: BusMessage) -> bool:
    """A critical STATE write: ``data["_priority"] == "critical"``."""
    return (msg.type == MessageType.STATE
            and isinstance(msg.data, dict)
            and msg.data.get("_priority") == "critical")


def is_command(msg: BusMessage) -> bool:
    """A STATE on a namespace declared a command. The bus marks every such
    message ``retain = False`` from the namespace's declaration."""
    return msg.type == MessageType.STATE and getattr(msg, "retain", True) is False


def msg_to_frame(msg: BusMessage) -> dict | None:
    """Classify a BusMessage onto a substream frame, or None when it does not
    cross (REQ-PEER-FORWARDED-TYPES).

    ``_bus/time`` is never carried (per-bus infrastructure). An ACK rides
    ``ack`` with its ``cid``; a critical STATE rides ``crit`` with its ``cid``;
    any other STATE rides ``state`` (an edge rewrites it to ``write``); an
    EVENT rides ``evt`` (REQ-PEER-EVENT-CARRIAGE). Every other message type
    (heartbeat, discovery, config, log entry) stays on its own bus.
    """
    if msg.namespace == "_bus/time":
        return None
    if msg.type == MessageType.ACK:
        ch = CH_ACK
    elif msg.type == MessageType.STATE:
        ch = CH_CRIT if is_critical(msg) else CH_STATE
    elif msg.type == MessageType.EVENT:
        ch = CH_EVT
    else:
        return None
    frame = {"ch": ch}
    frame.update(msg.to_json())
    if ch in (CH_CRIT, CH_ACK):
        frame["cid"] = msg.data.get("_cid") if isinstance(msg.data, dict) else None
    return frame


def frame_to_msg(frame: dict) -> BusMessage:
    """Rebuild the BusMessage a message frame carries.

    Raises ValueError (from ``BusMessage.from_json``) for an envelope whose gw,
    ttl_ms or present_at breaks its rule, and KeyError or ValueError for a frame
    that holds no envelope; the receiving transport counts either as malformed
    and drops the frame (REQ-PEER-INGRESS-GW).
    """
    env = {k: v for k, v in frame.items() if k not in _FRAMING_KEYS}
    if "type" not in env:
        raise ValueError(f"frame on channel {frame.get('ch')!r} holds no envelope type")
    msg = BusMessage.from_json(env)
    if not isinstance(msg.data, dict):
        raise ValueError(f"frame data must be an object, got {type(msg.data).__name__}")
    return msg


def _recvall(sock, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise OSError("peer connection closed")
        buf += chunk
    return bytes(buf)


def _encode(obj: dict) -> bytes:
    """A frame's body as the wire carries it: compact JSON, UTF-8."""
    return json.dumps(obj, separators=(",", ":")).encode("utf-8")


def frame_size(frame: dict) -> int:
    """The length of `frame`'s body on the wire, which the far reader's limit
    measures."""
    return len(_encode(frame))


def data_frame_over(frame: dict, max_payload_bytes: int | None) -> int | None:
    """The size of a DATA frame that is over `max_payload_bytes`, which its
    sender must refuse; None for a frame within it or a control frame."""
    if max_payload_bytes is None or frame.get("ch") not in MESSAGE_CHANNELS:
        return None
    size = frame_size(frame)
    return size if size > max_payload_bytes else None


def _send_frame(sock, obj: dict) -> None:
    body = _encode(obj)
    sock.sendall(struct.pack(">I", len(body)) + body)


class OversizeFrame(Exception):
    """A frame whose length is over the reader's receive limit."""

    def __init__(self, length: int, limit: int):
        super().__init__(f"frame of {length} bytes is over the receive limit of {limit}")
        self.length = length
        self.limit = limit


def _recv_frames(sock, limit: int | None = None,
                 limit_for: Callable[[object], int] | None = None):
    """Read frames. One longer than `limit` is refused from its length, before
    its body is read; one read whole that is longer than `limit_for(its ch)` is
    refused after. Either raises OversizeFrame."""
    while True:
        hdr = _recvall(sock, 4)
        (ln,) = struct.unpack(">I", hdr)
        if limit is not None and ln > limit:
            raise OversizeFrame(ln, limit)    # refused before the body is read
        frame = json.loads(_recvall(sock, ln).decode("utf-8"))
        if limit_for is not None:
            kind_limit = limit_for(frame.get("ch") if isinstance(frame, dict) else None)
            if ln > kind_limit:
                raise OversizeFrame(ln, kind_limit)
        yield frame


def _age_ttl(frame: dict, enqueued: float) -> dict:
    """The frame as it leaves the send queue: a ttl_ms it carries is reduced by
    the whole milliseconds the frame waited in the queue, never below 0
    (REQ-PEER-FRAME-CARRIES-TTL). The queued frame is not written, since one
    frame object may be queued on several sessions."""
    ttl = frame.get("ttl_ms")
    if not isinstance(ttl, int) or isinstance(ttl, bool):
        return frame
    waited_ms = int((time.monotonic() - enqueued) * 1000)
    if waited_ms <= 0:
        return frame
    out = dict(frame)
    out["ttl_ms"] = max(0, ttl - waited_ms)
    return out


def _close_socket(sock) -> None:
    """Shut the socket down for both directions, then close it.

    A bare close() is not enough when another thread is blocked in recv() on the
    socket, as a session's reader thread nearly always is: Linux keeps the socket
    open until that recv() returns, so the far end is sent no end of stream and the
    reader stays blocked. shutdown() acts at once on every platform: the far end
    reads end of stream and the blocked recv() returns."""
    shutdown = getattr(sock, "shutdown", None)  # a test's stand-in socket may have none
    if shutdown is not None:
        try:
            shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # already shut down, or the far end has gone
    try:
        sock.close()
    except OSError:
        pass


class MuxConn:
    """One multiplexed session over a connected socket.

    A single writer thread drains a HIGH queue (handshake, crit, ack) before a
    LOW queue (state, events, fetch), giving the substreams independent
    backpressure on the shared channel. A single reader thread parses frames
    and hands each to ``on_frame(conn, frame)``. An exception from
    ``on_frame`` does not end the session: it goes to ``on_error(conn, exc)``
    when one is given (which logs and counts it), and is logged here otherwise.
    """

    def __init__(
        self,
        sock,
        on_frame: Callable[["MuxConn", dict], None],
        on_close: Callable[["MuxConn"], None] | None = None,
        name: str = "mux",
        on_error: Callable[["MuxConn", BaseException], None] | None = None,
    ):
        self._sock = sock
        self._on_frame = on_frame
        self._on_close = on_close
        self._on_error = on_error
        self._name = name
        self._hi: deque[tuple[dict, float]] = deque()
        self._lo: deque[tuple[dict, float]] = deque()
        self._cv = threading.Condition()
        self._alive = True
        self._close_when_drained = False
        self._receive_limit: int | None = None
        self._limit_for: Callable[[object], int] | None = None
        self._on_oversize: Callable[["MuxConn", int, int], None] | None = None
        self._wt = threading.Thread(target=self._writer, name=f"{name}-w", daemon=True)
        self._rt = threading.Thread(target=self._reader, name=f"{name}-r", daemon=True)

    def start(self) -> None:
        """Start the writer and reader threads. The socket is made blocking first:
        the reader ends the session on any error, a read timeout included, and a
        session has no heartbeat, so a timeout left on the socket (a connect
        timeout, say) would end every session that is quiet for that long."""
        settimeout = getattr(self._sock, "settimeout", None)  # a test's stand-in may have none
        if settimeout is not None:
            settimeout(None)
        self._wt.start()
        self._rt.start()

    def set_receive_limit(self, max_bytes: int | None,
                          on_oversize: Callable[["MuxConn", int, int], None] | None = None,
                          limit_for: Callable[[object], int] | None = None) -> None:
        """Refuse any received frame longer than `max_bytes` (None: no limit)
        from its length, before its body is read, and, when `limit_for` is
        given, any frame read whole that is longer than `limit_for(its ch)`:
        `on_oversize(conn, length, limit)` is called and the session closes.
        Set it before `start`, so it covers the first frame (the handshake too)."""
        self._receive_limit = max_bytes
        self._limit_for = limit_for
        self._on_oversize = on_oversize

    @property
    def alive(self) -> bool:
        return self._alive

    def on_reader_thread(self) -> bool:
        """True when called on this session's reader thread (inside on_frame)."""
        return threading.current_thread() is self._rt

    def send(self, frame: dict) -> bool:
        """Enqueue a frame. Returns False if the connection is already dead."""
        ch = frame.get("ch")
        with self._cv:
            if not self._alive:
                return False
            (self._hi if ch in _HIGH else self._lo).append((frame, time.monotonic()))
            self._cv.notify()
        return True

    def drain_and_close(self) -> None:
        """Flush every queued frame, THEN shut down. Used for a handshake
        reject so the ``hello_reject`` frame reaches the peer before the socket
        closes (otherwise the peer just sees a bare connection drop)."""
        with self._cv:
            self._close_when_drained = True
            self._cv.notify()

    def _writer(self) -> None:
        while True:
            with self._cv:
                while (self._alive and not self._hi and not self._lo
                       and not self._close_when_drained):
                    self._cv.wait()
                if not self._alive:
                    return
                if self._hi:
                    item = self._hi.popleft()
                elif self._lo:
                    item = self._lo.popleft()
                else:
                    item = None  # drained + close requested
            if item is None:
                self._shutdown()
                return
            try:
                _send_frame(self._sock, _age_ttl(*item))
            except (OSError, TypeError, ValueError) as exc:
                if not isinstance(exc, OSError):
                    logger.error("[%s] frame not serialisable, session closed: %r",
                                 self._name, exc)
                self._shutdown()
                return

    def _reader(self) -> None:
        try:
            for frame in _recv_frames(self._sock, self._receive_limit, self._limit_for):
                if not self._alive:
                    break
                self._handle(frame)
        except OversizeFrame as exc:
            self._oversize(exc)
        except (OSError, ValueError):
            pass
        finally:
            self._shutdown()

    def _oversize(self, exc: OversizeFrame) -> None:
        """Report a refused oversize frame; the reader then closes the session."""
        logger.warning("[%s] %s; session closed", self._name, exc)
        if self._on_oversize is None:
            return
        try:
            self._on_oversize(self, exc.length, exc.limit)
        except Exception:  # noqa: BLE001 - reporting must not keep the session open
            logger.exception("[%s] on_oversize raised", self._name)

    def _handle(self, frame: dict) -> None:
        """Hand one frame to `on_frame`; a failure there must not end the session."""
        try:
            self._on_frame(self, frame)
        except Exception as e:  # noqa: BLE001 - a bad frame must not kill the session
            if self._on_error is None:
                logger.error(f"[{self._name}] frame handler error: {e}")
                return
            try:
                self._on_error(self, e)
            except Exception:  # noqa: BLE001
                logger.exception("[%s] on_error raised", self._name)

    def _shutdown(self) -> None:
        with self._cv:
            if not self._alive:
                return
            self._alive = False
            self._hi.clear()        # nobody sends what still waits, and it can be much: give the memory back
            self._lo.clear()
            self._cv.notify_all()
        _close_socket(self._sock)
        if self._on_close:
            try:
                self._on_close(self)
            except Exception as e:
                logger.error(f"[{self._name}] on_close error: {e}")

    def close(self) -> None:
        self._shutdown()
