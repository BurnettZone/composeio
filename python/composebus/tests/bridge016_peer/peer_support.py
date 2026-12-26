"""Stub transports, arrival helpers and a loopback segment lab for the peer transport
acceptance tests (composebus 0.1.6).

Only composebus names that already exist before the peer transport are imported at module level. Every name the
peer transport adds (PeerHub, PeerLink, ActuationGuard, Consent, CriticalAckOrigin, guarded_tick, ...) is
imported inside the test body that uses it, so a missing name fails one test, not the module.

Test convention (annex PROPKEY-CIO-COMPONENT): a message that "arrives with arrived_via X" is
delivered by a connector attached under the transport_id before X's first ':' (the stub's
`deliver`, or a real PeerLink/PeerHub over the wire). Where X names no attached transport, the
test hands the message to the guard's on_message callback directly (`hand_to_guard`), because the
bus stamps only from an attached connector. A message that "arrives" with arrived_via "" is a
local publish.
"""

from __future__ import annotations

import json
import socket
import struct
import sys
import threading
import time

import composebus
from composebus.bus import ComposeIOBus
from composebus.transport import (ActuationAllowMixin, BusMessage, MessageType,
                                  Transport)
from composebus.transport_contract import FarSide, TransportProfile

#: Assumption (the spec does not name it): the key that carries the composebus version in
#: hello and hello_ok. Every wire test below that sends or reads a version uses this name.
VERSION_KEY = "version"
#: The composebus version of this build.
COMPOSEBUS_VERSION = composebus.__version__


# --------------------------------------------------------------------------- #
# Stub transports.
# --------------------------------------------------------------------------- #

class Stub(Transport):
    """A minimal connector. Records what the bus sends through it; `deliver` hands a message
    to the bus as one arriving on this connector (the bus stamps arrived_via)."""

    def __init__(self, transport_id=None, *, bridge_profile=False):
        self.sent = []
        self._up = False
        self._subscribers = []
        super().__init__(transport_id=transport_id)
        if bridge_profile:
            self.profile = TransportProfile.bridge(far_side=FarSide.FULL_PEER)

    def send(self, message):
        self.sent.append(message)

    def subscribe(self, namespace, callback):
        pass

    def subscribe_all(self, callback):
        self._subscribers.append(callback)

    def unsubscribe(self, namespace, callback):
        pass

    def start(self):
        self._up = True

    def stop(self):
        self._up = False

    @property
    def is_connected(self) -> bool:
        return self._up

    def deliver(self, message):
        for cb in list(self._subscribers):
            cb(message)


class TableStub(ActuationAllowMixin, Stub):
    """A stub with an operator table (`actuation_allow`), read by its `allows` as the built-in
    transports read theirs (REQ-TRANSPORT-ACTUATION-ALLOW)."""

    def __init__(self, transport_id=None, actuation_allow=(), *, bridge_profile=False):
        Stub.__init__(self, transport_id, bridge_profile=bridge_profile)
        self._init_actuation_allow(actuation_allow)


class Actuator:
    """Records each call the guard makes to an actuator."""

    def __init__(self):
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)

    @property
    def values(self):
        return [args[-1] for args in self.calls]


class Tape:
    """Records every BusMessage a bus hands to its on_message callbacks, in order."""

    def __init__(self, bus):
        self._lock = threading.Lock()
        self.msgs = []
        bus.on_message(self._record)

    def _record(self, msg):
        with self._lock:
            self.msgs.append(msg)

    def snapshot(self):
        with self._lock:
            return list(self.msgs)

    def arrivals(self, namespace=None):
        """Messages that arrived through a connector (arrived_via set)."""
        return [m for m in self.snapshot()
                if m.arrived_via and (namespace is None or m.namespace == namespace)]


# --------------------------------------------------------------------------- #
# Message builders.
# --------------------------------------------------------------------------- #

_STATE_FIELDS = {"source": "panel", "gw": "", "arrived_via": "", "data": None,
                 "present_at": None, "ttl_ms": None}
_EVENT_FIELDS = {"data": None, "source": "panel", "gw": "", "arrived_via": ""}


def _with_defaults(builder, fields, defaults):
    """`fields` over `defaults`. An unknown field is a TypeError, as for a keyword argument."""
    unknown = sorted(set(fields) - set(defaults))
    if unknown:
        raise TypeError(f"{builder}() got unexpected keyword argument(s): {', '.join(unknown)}")
    return {**defaults, **fields}


def state(namespace, value, **fields):
    """A STATE. Optional fields, by keyword: source ("panel"), gw, arrived_via, data,
    present_at, ttl_ms."""
    f = _with_defaults("state", fields, _STATE_FIELDS)
    return BusMessage(namespace=namespace, type=MessageType.STATE, value=value,
                      source=f["source"], gw=f["gw"], arrived_via=f["arrived_via"],
                      data=dict(f["data"] or {}), present_at=f["present_at"],
                      ttl_ms=f["ttl_ms"])


def event(namespace, event_type, **fields):
    """An EVENT. Optional fields, by keyword: data, source ("panel"), gw, arrived_via."""
    f = _with_defaults("event", fields, _EVENT_FIELDS)
    return BusMessage(namespace=namespace, type=MessageType.EVENT, event_type=event_type,
                      data=dict(f["data"] or {}), source=f["source"], gw=f["gw"],
                      arrived_via=f["arrived_via"])


def legacy_marked(namespace, value, source="panel"):
    """A STATE carrying the 0.1.5 legacy mark, as a CanBridge local publish did."""
    return BusMessage(namespace=namespace, type=MessageType.STATE, value=value,
                      source=source, data={"relayed": True})


def deliver_over(connector, msg, arrived_via=""):
    """Hand `msg` to the bus as arriving over `connector`. A prior arrived_via carrying a
    detail (`can:7`) keeps its detail through the bus stamp."""
    msg.arrived_via = arrived_via
    connector.deliver(msg)


def hand_to_guard(bus, guard, msg):
    """The annex test convention for an arrived_via that names no attached transport: the
    guard's on_message callback is handed the message directly."""
    callbacks = [cb for cb in list(bus._on_message_callbacks)
                 if getattr(cb, "__self__", None) is guard]
    assert callbacks, "the guard registered no on_message callback on this bus"
    for cb in callbacks:
        cb(msg)


def refusal_rows(guard):
    """(reason, namespace, source, arrived_via, gw) for each refusal record, oldest first."""
    return [(r.reason, r.namespace, r.source, r.arrived_via, r.gw) for r in guard.refused]


# --------------------------------------------------------------------------- #
# Waiting, and the guard's registry pause.
# --------------------------------------------------------------------------- #

def wait_until(predicate, timeout=8.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


def mention(value, *parts):
    """True when the text of `value` (a str, tuple, dict or record) contains each part. The
    spec does not fix the shape of last_version_refusal, so this checks its content only."""
    text = repr(value)
    return all(part in text for part in parts)


def _caller_is_guard():
    """True when the frame two above is the guard's module (provenance.py)."""
    try:
        frame = sys._getframe(2)
    except ValueError:
        return False
    return "provenance" in frame.f_code.co_filename


class GuardPause:
    """Pauses the guard's callback on the delivering thread after it has read
    `bus.attachments()` and before it decides. The guard reads the registry snapshot through
    that method on its delivering thread (REQ-PEER-ACTUATION-GUARD-READS-RELAYED), so a
    wrapper on the bus instance is the hook. `arm()` makes the next such read block until
    `release()`."""

    def __init__(self, bus):
        self.reached = threading.Event()
        self._gate = threading.Event()
        self._armed = False
        self._real = bus.attachments
        bus.attachments = self._attachments

    def arm(self):
        self._armed = True

    def release(self):
        self._gate.set()

    def _attachments(self):
        snapshot = self._real()
        if self._armed and _caller_is_guard():
            self._armed = False
            self.reached.set()
            self._gate.wait(10.0)
        return snapshot


# --------------------------------------------------------------------------- #
# A loopback segment: one master bus with a PeerHub, edge buses with PeerLinks.
# --------------------------------------------------------------------------- #

class Lab:
    """Builds buses, hubs and links for one test and stops them afterwards."""

    def __init__(self):
        self._buses = []

    def bus(self, bus_id):
        bus = ComposeIOBus(bus_id=bus_id)
        self._buses.append(bus)
        return bus

    def master(self, hub_kw=None, bus_id="master"):
        from composebus.peer.hub import PeerHub
        kw = {"peer_id": "hub"}
        kw.update(hub_kw or {})
        hub = PeerHub(**kw)
        bus = self.bus(bus_id)
        bus.attach_connector(hub, "global")
        hub.bind_bus(bus)
        bus.start(announce_time=False)
        return bus, hub

    def edge(self, port, subscriptions, link_kw=None, bus_id="edge", wait=True):
        from composebus.peer.link import PeerLink
        kw = {"peer_id": "edge", "backoff_initial": 0.05, "connect_timeout": 2.0}
        kw.update(link_kw or {})
        link = PeerLink("127.0.0.1", port, list(subscriptions), **kw)
        bus = self.bus(bus_id)
        bus.attach_connector(link, "global")
        bus.start(announce_time=False)
        if wait:
            link.wait_ready(5.0)
        return bus, link

    def close(self):
        for bus in reversed(self._buses):
            try:
                bus.stop()
            except Exception:  # teardown only
                pass


# --------------------------------------------------------------------------- #
# A hand-written wire peer (4-byte big-endian length, then a JSON body). Used only for the
# frames a real PeerHub or PeerLink never sends: a version-less hello_ok, a 0.1.5 hello, a
# frame with a broken gw, a duplicate peer_id, and the frames of one session read raw.
# --------------------------------------------------------------------------- #

def send_frame(sock, obj):
    body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    sock.sendall(struct.pack(">I", len(body)) + body)


def _recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("peer closed")
        buf += chunk
    return bytes(buf)


def recv_frame(sock):
    (length,) = struct.unpack(">I", _recv_exact(sock, 4))
    return json.loads(_recv_exact(sock, length).decode("utf-8"))


class RawEdge:
    """An edge written by hand: dials a hub and sends one hello."""

    def __init__(self, port, hello, timeout=2.0):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        send_frame(self.sock, hello)
        self.frames = []

    def read_for(self, seconds):
        end = time.monotonic() + seconds
        out = []
        while time.monotonic() < end:
            try:
                out.append(recv_frame(self.sock))
            except socket.timeout:
                continue
            except (EOFError, OSError):
                break
        self.frames.extend(out)
        return out

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class RawHub:
    """A listening hub written by hand. `on_hello(hello_frame)` returns the frames it sends back.
    Every frame after the hello is kept in `received`."""

    def __init__(self, on_hello):
        self._on_hello = on_hello
        self.received = []
        self.hellos = []
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(4)
        self._srv.settimeout(10.0)
        self.port = self._srv.getsockname()[1]
        self._conn = None
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        try:
            conn, _ = self._srv.accept()
        except OSError:
            return
        self._conn = conn
        conn.settimeout(0.2)
        while True:
            try:
                frame = recv_frame(conn)
            except socket.timeout:
                continue
            except (EOFError, OSError, ValueError):
                return
            if frame.get("ch") == "hello":
                self.hellos.append(frame)
                for out in self._on_hello(frame):
                    try:
                        send_frame(conn, out)
                    except OSError:
                        return
            else:
                self.received.append(frame)

    def close(self):
        for sock in (self._conn, self._srv):
            try:
                if sock is not None:
                    sock.close()
            except OSError:
                pass


def wire_frame_of(msg, ch="state", **overrides):
    """A frame whose envelope is the one to_json gives for `msg` (assumed: the envelope
    keys sit beside `ch`), with `overrides` replacing envelope keys."""
    frame = {"ch": ch}
    frame.update(msg.to_json())
    frame.update(overrides)
    return frame
