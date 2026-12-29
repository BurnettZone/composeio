"""The MQTT transport of the bus client contract: IF-BCC-TRANSPORT over MQTT 5 (LINK-BCC-MQTT).

One `connect(params, will)` is ONE attempt: the client core owns the wait between attempts
(REQ-BCC-RECONNECT-BACKOFF), so paho never reconnects by itself. Each attempt connects on a
short-lived thread of its own, then runs under the repository's one supervised network loop
(`paho_compat.start_network_loop`, thread `mqtt-loop-bcc-<client id>`) until the link ends; the
result is told through `on_link` exactly once each way, and the loop of a link that ended is stopped
so it never reconnects. A broker that refuses protocol 5 is logged once, as 3.1.1 only, and is never
spoken to as 3.1.1 (REQ-BCC-MQTT-VERSION). A clean `disconnect()` waits, at most L-STOP-FLUSH s,
for the broker to acknowledge every QoS 1 publish, then sends DISCONNECT (reason 0x00).

Nothing a received message holds reaches paho's loop as an exception: the client's callback is
guarded here too, so one message can never end the loop (and so the link). `after_subscribed(fn)`
calls `fn` once every message the broker sent for the SUBSCRIBEs made so far (their retained
copies) has been handed on: a SUBSCRIBE of a filter no one publishes on is sent after them, and
its SUBACK, which the broker writes after the retained copies of the earlier ones, calls `fn`.
"""
from __future__ import annotations

import json
import logging
import math
import threading

import paho.mqtt.client as paho
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from paho.mqtt.subscribeoptions import SubscribeOptions

from composeio.paho_compat import new_paho_client, start_network_loop, stop_network_loop

from .constants import LIMITS
from .names import parse_broker, topic

logger = logging.getLogger("composeio.bus_contract")

#: MQTT 5 CONNACK reason 0x84, Unsupported Protocol Version: what paho reads from a 3.1.1 broker's
#: "unacceptable protocol version" answer to a version 5 CONNECT.
UNSUPPORTED_PROTOCOL = 0x84
MQTT_MAX_PAYLOAD = 268435455
MQTT_MAX_EXPIRY = 2 ** 32 - 1
DECLARATION = {"max-payload-bytes": MQTT_MAX_PAYLOAD,
               "carried-kinds": ["CK-STATE", "CK-EVENT", "CK-COMMAND", "CK-LOG", "CK-ACK"],
               "retains-state": "yes", "carries-identity": "yes", "carries-seq": "yes",
               "carries-source": "yes", "lossy": "yes"}


class _Attempt:
    """One connection attempt and the link it opens: reports up at most once and down at most once."""

    def __init__(self, owner, client):
        self.owner, self.client = owner, client
        self.up = self.down = self.closing = False
        self.lock = threading.Lock()
        self.barriers: dict = {}

    def report(self, up: bool) -> None:
        with self.lock:
            if (up and (self.up or self.down)) or (not up and self.down):
                return
            if up:
                self.up = True
            else:
                self.down = True
        self.owner.link_changed(self, up)


class MqttTransport:
    def __init__(self, broker: str, *, name: str = "client"):
        self.host, self.port = parse_broker(broker)
        self.transport_id = f"mqtt:{self.host}:{self.port}"
        self._name = name
        self._on_message = self._on_link = None
        self._attempt: _Attempt | None = None
        self._thread: threading.Thread | None = None
        self._said_311 = False
        self._lock = threading.Lock()

    # -- IF-BCC-TRANSPORT ------------------------------------------------------------------
    def on_message(self, callback) -> None:
        self._on_message = callback

    def on_link(self, callback) -> None:
        self._on_link = callback

    def declaration(self) -> dict:
        return json.loads(json.dumps(DECLARATION))

    def connect(self, params: dict, will) -> None:
        client = new_paho_client(mqtt=paho, client_id=params["client_id"], protocol=paho.MQTTv5,
                                 reconnect_on_failure=False)
        if will is not None:
            client.will_set(topic(will.scope, will.ns), bytes(will), qos=1, retain=True,
                            properties=_expiry(PacketTypes.WILLMESSAGE, will.exp))
        attempt = _Attempt(self, client)
        client.on_connect = lambda c, u, f, rc, p=None: self._connected(attempt, rc)
        client.on_message = lambda c, u, m: self._arrived(m)
        client.on_subscribe = lambda c, u, mid, *rest: self._subacked(attempt, mid)
        client.on_disconnect = lambda c, u, rc, p=None: self._ended(attempt)
        with self._lock:
            self._attempt = attempt
        self._name = params["client_id"]
        self._thread = threading.Thread(target=self._open, args=(attempt, params),
                                        name=f"bcc-connect-{self._name}", daemon=True)
        self._thread.start()

    def disconnect(self) -> None:
        with self._lock:
            attempt, self._attempt = self._attempt, None
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(5)                  # an attempt still connecting finishes first
        if attempt is not None:
            attempt.closing = attempt.down = True   # a link this side closes is not "lost"
            stop_network_loop(attempt.client, timeout=LIMITS["L-STOP-FLUSH"])

    def send(self, message, qos: int, retain: bool) -> bool:
        attempt = self._attempt
        if attempt is None or not attempt.up:
            return False
        props = _expiry(PacketTypes.PUBLISH, getattr(message, "exp", None)) if retain else None
        info = attempt.client.publish(topic(message.scope, message.ns), bytes(message), qos=qos,
                                      retain=retain, properties=props)
        return info.rc == paho.MQTT_ERR_SUCCESS

    def subscribe(self, filter: str) -> None:
        attempt = self._attempt
        if attempt is not None and attempt.up:
            attempt.client.subscribe(filter, options=SubscribeOptions(qos=1, noLocal=True))

    def unsubscribe(self, filter: str) -> None:
        attempt = self._attempt
        if attempt is not None and attempt.up:
            attempt.client.unsubscribe(filter)

    def after_subscribed(self, fn) -> None:
        """Call `fn` (on paho's loop thread) once the broker has answered every SUBSCRIBE made so
        far and the messages it sent for them have been handed on; never if the link ends first."""
        attempt = self._attempt
        if attempt is None or not attempt.up:
            return
        barrier = f"composeio/local/_device/{self._name}/_subscribed"
        with attempt.lock:
            result, mid = attempt.client.subscribe(barrier, options=SubscribeOptions(qos=0))
            if result == paho.MQTT_ERR_SUCCESS:
                attempt.barriers[mid] = (fn, barrier)

    # -- paho's side -----------------------------------------------------------------------
    def _open(self, attempt: _Attempt, params: dict) -> None:
        try:
            attempt.client.connect(self.host, self.port, keepalive=params["keepalive"],
                                   clean_start=True)
        except Exception as exc:  # noqa: BLE001 - any failure of the attempt is a link that is down
            logger.debug("bus_contract %s: MQTT attempt to %s:%d failed: %s: %s", self._name,
                         self.host, self.port, type(exc).__name__, exc)
            attempt.report(False)
            return
        if attempt.closing:
            stop_network_loop(attempt.client, timeout=0)    # stopped while it connected
            return
        start_network_loop(attempt.client, name=f"bcc-{self._name}",
                           on_down=lambda exc: self._ended(attempt))

    def _ended(self, attempt: _Attempt) -> None:
        """The link of `attempt` is gone (paho's on_disconnect, or a crash of its loop): told once,
        and its loop is stopped so that only the client core reconnects."""
        if attempt.closing:
            return
        attempt.report(False)
        stop_network_loop(attempt.client, timeout=0)

    def _connected(self, attempt: _Attempt, rc) -> None:
        code = getattr(rc, "value", rc)
        if code == 0:
            self._said_311 = False
            attempt.report(True)
            return
        if code == UNSUPPORTED_PROTOCOL and not self._said_311:
            self._said_311 = True
            logger.warning("bus_contract %s: the broker at %s:%d is MQTT 3.1.1 only; this client "
                           "speaks MQTT 5 and does not connect as 3.1.1", self._name, self.host,
                           self.port)
        attempt.report(False)

    def link_changed(self, attempt: _Attempt, up: bool) -> None:
        if attempt is self._attempt and self._on_link is not None:
            self._on_link(up)

    def _subacked(self, attempt: _Attempt, mid) -> None:
        with attempt.lock:
            fn, barrier = attempt.barriers.pop(mid, (None, None))
        if fn is None:
            return
        try:
            attempt.client.unsubscribe(barrier)
            fn()
        except Exception:  # noqa: BLE001 - never into paho's loop
            logger.exception("bus_contract %s: the after-subscribed call raised", self._name)

    def _arrived(self, message) -> None:
        if self._on_message is None:
            return
        try:
            remaining = getattr(getattr(message, "properties", None), "MessageExpiryInterval", None)
            age = _age(message.payload, remaining) if message.retain else None
            self._on_message(message.topic, message.payload, bool(message.retain), age)
        except Exception:  # noqa: BLE001 - a received message never ends paho's loop
            logger.exception("bus_contract %s: a message on %r raised in the client", self._name,
                             getattr(message, "topic", None))


def _expiry(packet_type, exp):
    """The Message Expiry Interval property; an expiry it cannot hold (4 bytes) raises ValueError,
    which the client core refuses (it never sends a frame that cannot be written)."""
    if exp is None:
        return None
    if not 0 <= exp <= MQTT_MAX_EXPIRY:
        raise ValueError(f"an expiry of {exp} s does not fit MQTT 5's 4-byte Message Expiry Interval")
    props = Properties(packet_type)
    props.MessageExpiryInterval = int(exp)
    return props


def _age(payload: bytes, remaining):
    """REQ-BCC-RETAINED-AGE-ON-RECEIVE: the envelope `exp` less the remaining expiry, else unknown."""
    if remaining is None:
        return None
    try:
        exp = json.loads(payload).get("exp")
    except (ValueError, AttributeError, UnicodeError, RecursionError):
        return None
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or not math.isfinite(exp):
        return None
    return max(0.0, float(exp) - float(remaining))
