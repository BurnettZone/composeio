"""The MQTT media lane: a second MQTT connection per lane (spec 108, CMP-MEDIA-LANE-MQTT).

A lane is NEVER the control connection (DEC-MEDIA-SEPARATE-CONNECTION): one MQTT connection
delivers in order on one socket, so a large frame in front of a control message delays it. Each
lane name gets one MQTT 5 client of its own, with its own socket and its own supervised network
loop, built and connected by the same helpers as ``MQTTTransport`` (``new_paho_client``,
``connect_with_backoff``), to the same broker, port and login, unless the stream description names
another broker for the lane (``use_broker``).

CLIENT IDS. A broker keeps one connection per client id and evicts the older one, so
every lane connection's id is unique per process and role: the control connection's id, then
``-media-``, the lane name, ``-pub`` or ``-sub``, and six random hex digits. A lane object opens a
publishing connection (``publish_media``, ``open``) and a subscribing one (``subscribe_media``) per
lane name as it needs them; two lane objects, or two relays, never share one.

NEWEST WINS DOWN TO THE SOCKET. At most one frame per variant is handed to the MQTT
client and not yet written to the socket; until it is, the lane reports the variant not ready and
the newer frame waits in the lane's holder, where a newer one still replaces it (``shed``). So on a
link slower than its budget the age of what arrives stays bounded instead of growing with paho's
queue. What stays queued is the path's own buffering (the sockets and the slow link's buffer),
which this lane does not set.

NO RECONNECT BETWEEN THE CHECK AND THE HAND-OFF. A send checks the broker's packet limit and the
connection under one lock and holds the connection's ``handoff`` lock until paho has the packet. A
disconnect or a CONNACK takes that lock too, so a smaller limit cannot arrive in between. (Under
the supervised loop paho's ``publish()`` only queues, so holding the lock there cannot block on
the network or on a callback.)

A LINK DROP NEVER LEAVES A VARIANT WAITING. paho discards its unsent packets when it reconnects, so
the frame a variant was waiting on will never be written. Each connection has a generation: a
disconnect advances it and forgets every waiting frame, under one lock. A send records its frame
as waiting only if the generation it read before handing the frame to paho is still current, so
a disconnect that lands between the hand-off and the record cannot leave a stale entry behind.

STOPPING. ``stop()`` first closes the lane to new work (a publish, subscribe or ``open()`` after
that point is refused with RuntimeError and opens no connection), then closes every connection,
together and within about 1.5 seconds. A connection still open after a second is ended: its
DISCONNECT is asked for again (a stop that lands while paho 1.6.1 is inside ``reconnect()`` loses
the first one) and its socket is shut (a stalled link will not take the DISCONNECT queued behind
a frame), since a media lane has nothing it must deliver.

THE BROKER'S PACKET LIMIT. A broker drops the connection of a client that sends a packet over
its limit, so a frame over it would be lost with the connection. An MQTT 5 broker may announce
that limit in its CONNACK (Maximum Packet Size, the whole packet: fixed header, topic, properties
and payload). The lane reads it from every CONNACK and refuses, at publish with
MediaFrameTooLarge (a ValueError), a frame whose PUBLISH would be larger, so such a frame is never
sent and never drops the
connection. A frame already held when a connection to a broker with a smaller limit comes up is
not sent either (counted ``send_failed`` and ``over_broker_limit``). The lane's own cap,
``max_payload_bytes`` (the frame header plus the codec bytes), is 1,048,576 bytes unless
``options`` sets another; the smaller of it and the broker's limit wins.

Frames go on ``_media/<lane>/<variant id>`` at QoS 0, never retained; the lane subscribes those
topics at QoS 0 and nothing else. A lane that is down drops what is offered (counted
``send_failed``) and never replays it: paho discards its unsent QoS 0 packets on reconnect, and
this lane does not call publish while it is down. A lane that cannot connect retries with backoff
and counts its failures; it never touches the control connection.
"""
from __future__ import annotations

import dataclasses
import logging
import secrets
import socket
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

from composebus.media import (_NO_BUDGET, HEADER_LENGTH, MediaFrameTooLarge, MediaLaneTransport,
                              check_id, media_topic, require_budget)
from composebus.transport_contract import LinkDeclaration
from composeio.paho_compat import new_paho_client, stop_network_loop
from composeio.transport_mqtt import (MQTT_MAX_PAYLOAD_BYTES, MQTTTransport, _broker_host_error,
                                      _connect_properties, connect_with_backoff)

logger = logging.getLogger("composeio.media_lane_mqtt")

#: The lane's own cap on a payload (the frame header plus the codec bytes) when ``options`` sets
#: none: 1 MiB, not MQTT's protocol maximum, which no broker in use takes.
DEFAULT_MAX_PAYLOAD_BYTES = 1_048_576
#: The stem of every lane connection's client id when ``options`` gives none.
DEFAULT_CLIENT_ID = "composeio"
#: How long ``stop()`` gives the lane's connections, together, to close.
STOP_TIMEOUT_S = 1.5
#: Of that, how long a connection has to send its DISCONNECT before its socket is shut.
_STOP_GRACE_S = 1.0


def _parse_broker(broker: str):
    host, _, port = broker.rpartition(":") if ":" in broker else (broker, "", "")
    return (host, int(port)) if port else (broker, None)


ROLES = ("pub", "sub")


def _varint_len(n: int) -> int:
    return 1 if n < 128 else 2 if n < 16_384 else 3 if n < 2_097_152 else 4


def publish_packet_size(topic: str, payload_len: int) -> int:
    """The bytes of an MQTT 5 PUBLISH at QoS 0 with no properties, as the broker's Maximum
    Packet Size counts them: the fixed header (one byte and the remaining length), the topic
    (two length bytes and its UTF-8 bytes), the property length (one byte, 0) and the payload."""
    remaining = 2 + len(topic.encode("utf-8")) + 1 + payload_len
    return 1 + _varint_len(remaining) + remaining


class _LaneClient:
    """One (lane name, role)'s own MQTT client, its routing table and, per frame topic, the
    publish handed to paho and not yet written to the socket. ``generation`` advances at each
    disconnect; a publish handed to paho in an older generation is never recorded."""

    def __init__(self, owner: "MQTTMediaLane", lane: str, role: str, host: str, port: int):
        import paho.mqtt.client as mqtt
        self._again = mqtt.MQTT_ERR_AGAIN
        self.lane, self.role, self.host, self.port = lane, role, host, port
        self.client_id = f"{owner.client_id}-media-{lane}-{role}-{secrets.token_hex(3)}"
        self.lock = threading.Lock()
        self.handoff = threading.RLock()        # taken before ``lock``, never after it
        self.routes: Dict[str, List[Callable[[bytes], None]]] = {}
        self.unsent: Dict[str, object] = {}
        self.generation = 0
        self.connected = False
        self.max_packet: Optional[int] = None   # the broker's, from its last CONNACK
        self.counts = {"connect_failures": 0, "disconnects": 0, "connects": 0,
                       "messages": 0, "unrouted": 0, "over_broker_limit": 0}
        self.client = new_paho_client(mqtt=mqtt, client_id=self.client_id,
                                      protocol=mqtt.MQTTv5)
        if owner.username:
            self.client.username_pw_set(owner.username, owner.password)
        self.client.on_connect = self._on_connect
        self.client.on_connect_fail = self._on_connect_fail
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        bad = _broker_host_error(host)
        if bad is not None:
            raise ValueError(f"media lane {lane!r}: {bad}")
        connect_with_backoff(self.client, host, port, keepalive=60,
                             min_delay=owner.reconnect_min_delay_s,
                             max_delay=owner.reconnect_max_delay_s,
                             clean_start=True, properties=_connect_properties())

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        if rc != 0:
            with self.lock:
                self.counts["connect_failures"] += 1
            logger.warning("media lane %s: CONNACK refused (rc=%s)", self.lane, rc)
            return
        announced = getattr(properties, "MaximumPacketSize", None)
        with self.handoff, self.lock:
            self.max_packet = announced         # before `connected`: no send sees the old one
            self.connected = True
            self.counts["connects"] += 1
            topics = list(self.routes)
        for topic in topics:
            client.subscribe(topic, qos=0)
        logger.info("media lane %s connected to %s:%s as %s (broker's Maximum Packet Size %s)",
                    self.lane, self.host, self.port, self.client_id, announced)

    def _on_connect_fail(self, client, userdata):
        with self.lock:
            self.counts["connect_failures"] += 1

    def _on_disconnect(self, client, userdata, rc, properties=None):
        with self.handoff, self.lock:          # paho reconnects only after this returns
            was = self.connected
            self.connected = False
            self.generation += 1                # a publish handed on before this is stale
            self.unsent.clear()                 # paho drops its unsent packets on reconnect
            if was:
                self.counts["disconnects"] += 1
        if rc != 0 and was:
            logger.warning("media lane %s lost its connection (rc=%s); reconnecting",
                           self.lane, rc)

    def _on_message(self, client, userdata, msg):
        with self.lock:
            self.counts["messages"] += 1
            offers = list(self.routes.get(msg.topic, ()))
            if not offers:
                self.counts["unrouted"] += 1
        for offer in offers:
            offer(bytes(msg.payload))

    def add(self, topic: str, offer) -> None:
        with self.lock:
            first = topic not in self.routes
            self.routes.setdefault(topic, []).append(offer)
            connected = self.connected
        if first and connected:
            self.client.subscribe(topic, qos=0)

    def remove(self, topic: str, offer) -> None:
        with self.lock:
            offers = self.routes.get(topic, [])
            if offer in offers:
                offers.remove(offer)
            last = topic in self.routes and not offers
            if last:
                del self.routes[topic]
            connected = self.connected
        if last and connected:
            self.client.unsubscribe(topic)

    def over_limit(self, topic: str, payload_len: int) -> Optional[int]:
        """The broker's Maximum Packet Size when a PUBLISH of ``payload_len`` bytes on ``topic``
        would be larger than it, else None (also when the broker announced none)."""
        with self.lock:
            return self._over_limit_locked(topic, payload_len)

    def _over_limit_locked(self, topic: str, payload_len: int) -> Optional[int]:
        limit = self.max_packet
        if limit is not None and publish_packet_size(topic, payload_len) > limit:
            return limit
        return None

    def ready(self, topic: str) -> bool:
        """False while the last frame handed to paho on ``topic`` is not yet on the socket. A
        lane that is down is ready: its send fails at once and is counted."""
        with self.lock:
            info = self.unsent.get(topic) if self.connected else None
        if info is None:
            return True
        try:
            done = info.is_published()
        except (RuntimeError, ValueError):      # the publish failed: nothing is waiting
            done = True
        if done:
            with self.lock:
                if self.unsent.get(topic) is info:
                    del self.unsent[topic]
        return done

    def send(self, topic: str, payload: bytes) -> bool:
        """Hand ``payload`` to paho; True when paho took it. The frame is recorded as waiting
        on the socket only if no disconnect came between the hand-off and the record: paho
        drops the packets of a lost connection, so a stale record would never clear."""
        with self.handoff:                      # no reconnect between the check and paho
            with self.lock:
                if self._over_limit_locked(topic, len(payload)) is not None:
                    self.counts["over_broker_limit"] += 1   # never sent: it would drop the link
                    return False
                if not self.connected:
                    return False
                generation = self.generation
            info = self.client.publish(topic, payload, qos=0, retain=False)
        if getattr(info, "rc", 1) not in (0, self._again):     # AGAIN: queued, socket full
            return False
        with self.lock:
            if self.generation == generation:
                self.unsent[topic] = info
        return True

    def snapshot(self) -> dict:
        with self.lock:
            return {**self.counts, "connected": self.connected,
                    "broker": f"{self.host}:{self.port}", "client_id": self.client_id,
                    "max_packet_size": self.max_packet}

    def stop(self, timeout: float = _STOP_GRACE_S) -> None:
        with self.lock:
            self.connected = False
            self.generation += 1
            self.unsent.clear()
        stop_network_loop(self.client, timeout=timeout)

    def abort(self) -> None:
        """End a connection that did not close in time. Two causes are known: its DISCONNECT
        waits behind frames a stalled link will not take (so its socket is shut), and a stop
        that landed while paho 1.6.1 was inside ``reconnect()``, which resets the state that
        ``disconnect()`` set, so the loop would connect and run on (so ``disconnect()`` is
        asked again). Called until the loop ends."""
        try:
            self.client.disconnect()
        except Exception:  # noqa: BLE001 - stopping must not raise
            pass
        try:
            sock = self.client.socket()
            if sock is not None:
                sock.shutdown(socket.SHUT_RDWR)
        except (OSError, AttributeError):
            pass


@dataclasses.dataclass(frozen=True)
class MQTTMediaLaneOptions:
    """The optional settings of an ``MQTTMediaLane``. ``client_id``: the control connection's
    id, the stem of every lane connection's id (None: "composeio"). ``username`` and
    ``password``: the login (the password is left out of the repr). For these three None means
    "not given", so ``for_transport`` can refuse any that is given. ``max_payload_bytes``: the
    lane's cap on a payload, the frame header plus the codec bytes (None: 1,048,576; never more
    than MQTT's protocol maximum); the broker's Maximum Packet Size, when its CONNACK announces
    one, caps it further. ``lane_brokers``: lane name to ``host[:port]``, as
    ``use_broker``. ``reconnect_min_delay_s`` and ``reconnect_max_delay_s``: the backoff
    (default ``MQTTTransport``'s). ``clock``: a callable of unix seconds that judges late and
    age (the app's ``bus.bus_time``). ``monotonic``: default ``time.monotonic``.
    ``beyond_home``: the operator's mark that the lane's link reaches beyond the home network
    (such a lane is refused at start)."""
    client_id: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = dataclasses.field(default=None, repr=False)
    max_payload_bytes: Optional[int] = None
    lane_brokers: Optional[Dict[str, str]] = None
    reconnect_min_delay_s: Optional[float] = None
    reconnect_max_delay_s: Optional[float] = None
    clock: Optional[Callable[[], float]] = None
    monotonic: Optional[Callable[[], float]] = None
    beyond_home: bool = False


class MQTTMediaLane(MediaLaneTransport):
    """Media lanes over MQTT, one connection per lane name, opened on first use (or by
    ``open``). Its link: ``max_payload_bytes`` the configured cap (1,048,576 by default, at most
    the protocol maximum; a broker's announced Maximum Packet Size caps a frame further at
    publish), ``lossy`` True, ``ordered`` None, ``retains_state`` False,
    ``carries_present_at`` True, ``clock_shared`` None, ``carried_kinds`` {media} and
    ``media_bytes_per_s`` the configured value.

    ``media_bytes_per_s`` is REQUIRED and has no default (a link of unknown rate is read as the
    weakest): leaving it out raises ValueError naming
    it, and None or 0 makes ``start()`` refuse the lane. Every other setting is a field of
    ``options`` (``MQTTMediaLaneOptions``)."""

    RECONNECT_MIN_DELAY_S = MQTTTransport.RECONNECT_MIN_DELAY_S
    RECONNECT_MAX_DELAY_S = MQTTTransport.RECONNECT_MAX_DELAY_S

    def __init__(self, broker: str = "localhost", port: int = 1883, *,
                 media_bytes_per_s=_NO_BUDGET, options: Optional[MQTTMediaLaneOptions] = None):
        o = options if options is not None else MQTTMediaLaneOptions()
        cap = min(MQTT_MAX_PAYLOAD_BYTES, DEFAULT_MAX_PAYLOAD_BYTES if o.max_payload_bytes is None
                  else o.max_payload_bytes)
        super().__init__(LinkDeclaration(
            max_payload_bytes=cap, lossy=True, ordered=None, retains_state=False,
            carries_present_at=True, clock_shared=None, carried_kinds=frozenset({"media"}),
            media_bytes_per_s=require_budget(media_bytes_per_s, "MQTTMediaLane")),
            clock=o.clock, monotonic=o.monotonic, beyond_home=o.beyond_home)
        self.broker, self.port = broker, port
        self.client_id = DEFAULT_CLIENT_ID if o.client_id is None else o.client_id
        self.username, self.password = o.username, o.password
        self.reconnect_min_delay_s = (self.RECONNECT_MIN_DELAY_S if o.reconnect_min_delay_s is None
                                      else o.reconnect_min_delay_s)
        self.reconnect_max_delay_s = (self.RECONNECT_MAX_DELAY_S if o.reconnect_max_delay_s is None
                                      else o.reconnect_max_delay_s)
        self._lane_brokers: Dict[str, str] = {}
        self._clients: Dict[Tuple[str, str], _LaneClient] = {}
        self._clients_lock = threading.Lock()
        self._accepting = False                 # True from start() until stop() begins
        for lane, b in (o.lane_brokers or {}).items():
            self.use_broker(lane, b)

    @classmethod
    def for_transport(cls, transport: MQTTTransport, *, media_bytes_per_s=_NO_BUDGET,
                      options: Optional[MQTTMediaLaneOptions] = None) -> "MQTTMediaLane":
        """A lane on the same broker, port, login and client id stem as a control
        ``MQTTTransport``; ``media_bytes_per_s`` is required, and every other setting is a
        field of ``options``. The login and the client id come from the transport: ``options``
        that sets any of them, even to the default value, is a TypeError."""
        o = options if options is not None else MQTTMediaLaneOptions()
        given = [k for k in ("client_id", "username", "password") if getattr(o, k) is not None]
        if given:
            raise TypeError(f"for_transport takes {', '.join(given)} from the transport; "
                            f"leave it out of options")
        o = dataclasses.replace(o, client_id=transport._client_id,
                                username=transport._username, password=transport._password)
        return cls(transport._broker, transport._port, media_bytes_per_s=media_bytes_per_s,
                   options=o)

    def use_broker(self, lane: str, broker: str) -> None:
        """Connect ``lane`` to the broker a description's ``transport.broker`` names (``host``
        or ``host:port``) instead of the control connection's. Before the lane is opened."""
        check_id("lane", lane)
        from composeio.media import MediaDescriptorError, _check_broker
        try:
            _check_broker("broker", broker)
        except MediaDescriptorError as exc:
            raise ValueError(str(exc)) from None
        with self._clients_lock:
            if any(key[0] == lane for key in self._clients):
                raise RuntimeError(f"media lane {lane!r} is already open")
            self._lane_brokers[lane] = broker

    def _client(self, lane: str, role: str) -> _LaneClient:
        with self._clients_lock:
            lc = self._clients.get((lane, role))
            if lc is None:
                if not self._accepting:
                    raise RuntimeError(f"MQTTMediaLane is stopped: lane {lane!r} is not "
                                       f"opened")
                host, port = self.broker, self.port
                if lane in self._lane_brokers:
                    host, p = _parse_broker(self._lane_brokers[lane])
                    port = p if p is not None else self.port
                lc = self._clients[(lane, role)] = _LaneClient(self, lane, role, host, port)
            return lc

    def open(self, lane: str, role: str = "pub") -> None:
        """Open the lane's publishing (or, ``role="sub"``, subscribing) connection now rather
        than on first use."""
        self._require_started()
        check_id("lane", lane)
        if role not in ROLES:
            raise ValueError(f"role must be one of {ROLES}, got {role!r}")
        self._client(lane, role)

    def _lane_clients(self, lane: str) -> List[_LaneClient]:
        with self._clients_lock:
            return [lc for key, lc in self._clients.items() if key[0] == lane]

    def is_connected(self, lane: str) -> bool:
        """The lane has a connection open and every one of its connections is up."""
        snaps = [lc.snapshot() for lc in self._lane_clients(lane)]
        return bool(snaps) and all(s["connected"] for s in snaps)

    def _check_payload(self, lane, variant, size) -> None:
        """The link's cap, then the broker's Maximum Packet Size from the publishing
        connection's last CONNACK (none before it has connected: such a frame is not sent)."""
        super()._check_payload(lane, variant, size)
        with self._clients_lock:
            lc = self._clients.get((lane, "pub"))
        topic = media_topic(lane, variant)
        limit = None if lc is None else lc.over_limit(topic, size)
        if limit is not None:
            raise MediaFrameTooLarge(
                f"data of {size - HEADER_LENGTH} bytes on {topic} makes a PUBLISH of "
                f"{publish_packet_size(topic, size)} bytes, over the broker's "
                f"Maximum Packet Size {limit} (announced in its CONNACK)")

    def _ready(self, lane, variant) -> bool:
        with self._clients_lock:
            lc = self._clients.get((lane, "pub"))
        return lc is None or lc.ready(media_topic(lane, variant))

    def _send(self, lane, variant, payload) -> bool:
        return self._client(lane, "pub").send(media_topic(lane, variant), payload)

    def _subscribe(self, lane, variant, offer) -> None:
        self._client(lane, "sub").add(media_topic(lane, variant), offer)

    def _unsubscribe(self, lane, variant, offer) -> None:
        with self._clients_lock:
            lc = self._clients.get((lane, "sub"))
        if lc is not None:
            lc.remove(media_topic(lane, variant), offer)

    def _connect_failures(self) -> int:
        with self._clients_lock:
            clients = list(self._clients.values())
        return sum(lc.snapshot()["connect_failures"] for lc in clients)

    def counters(self) -> dict:
        """The publisher's counters and the lane's ``connect_failures`` (every connection's
        failed attempts), and per lane name its connections' counters summed (among them
        ``over_broker_limit``), ``connected`` (all up), ``broker``, ``clients`` (role -> client
        id) and ``max_packet_size`` (the broker's announced limit, or None)."""
        out = dict(super().counters())
        with self._clients_lock:
            clients = dict(self._clients)
        lanes: Dict[str, dict] = {}
        for (lane, role), lc in sorted(clients.items()):
            snap = lc.snapshot()
            row = lanes.setdefault(lane, {"connect_failures": 0, "disconnects": 0, "connects": 0,
                                          "messages": 0, "unrouted": 0, "over_broker_limit": 0,
                                          "connected": True, "broker": snap["broker"],
                                          "clients": {}, "max_packet_size": None})
            for k in ("connect_failures", "disconnects", "connects", "messages", "unrouted",
                      "over_broker_limit"):
                row[k] += snap[k]
            if role == "pub" or row["max_packet_size"] is None:
                row["max_packet_size"] = snap["max_packet_size"]
            row["connected"] = row["connected"] and snap["connected"]
            row["clients"][role] = snap["client_id"]
        out["lanes"] = lanes
        return out

    def _start(self) -> None:
        with self._clients_lock:
            self._accepting = True

    def _stop(self) -> None:
        """Close every connection together, within STOP_TIMEOUT_S. No connection can be
        opened once this has taken the lock."""
        with self._clients_lock:
            self._accepting = False
            clients, self._clients = list(self._clients.values()), {}
        deadline = time.monotonic() + STOP_TIMEOUT_S
        closers = [threading.Thread(target=lc.stop, daemon=True,
                                    name=f"media-lane-stop-{lc.lane}-{lc.role}")
                   for lc in clients]
        for t in closers:
            t.start()
        grace = time.monotonic() + _STOP_GRACE_S
        for t in closers:
            t.join(max(0.0, grace - time.monotonic()))
        late = [(lc, t) for lc, t in zip(clients, closers) if t.is_alive()]
        for lc, _ in late:
            logger.warning("media lane %s (%s) did not close in %.1f s; ending it",
                           lc.lane, lc.role, _STOP_GRACE_S)
        while late and time.monotonic() < deadline:
            for lc, _ in late:
                lc.abort()
            time.sleep(0.02)
            late = [(lc, t) for lc, t in late if t.is_alive()]
        for lc, _ in late:
            logger.error("media lane %s (%s): its network loop did not end", lc.lane, lc.role)


__all__ = ["DEFAULT_MAX_PAYLOAD_BYTES", "MQTTMediaLane", "MQTTMediaLaneOptions",
           "publish_packet_size"]
