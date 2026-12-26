"""MQTT transport binding.

DP-CIO-6: Same bus semantics over MQTT as over local/I2C/CAN.

Topic mapping: composeio/{scope}/{namespace}
  - composeio/global/ftl_arm
  - composeio/local/office_lights  (local scope still published for bus monitors)
  - composeio/_bus/time

QoS: 1 for state messages (at-least-once), 0 for events (fire-and-forget)
"""

from __future__ import annotations
import json
import logging
import math
import threading
import time
from collections import defaultdict
from typing import Callable

from composeio.transport import Transport, BusMessage, MessageType
from composebus.transport import ActuationAllowMixin, UnknownMessageTypeName
from composebus.transport_contract import (
    FarSide, LinkDeclaration, TransportProfile, apply_link_time_relation)

#: The MQTT protocol maximum payload: the limit of the Remaining Length field
#: ([LINK-MQTT], [REQ-TRANSPORT-DECLARED-RATES]).
MQTT_MAX_PAYLOAD_BYTES = 268435455
# Reuse by reference, never fork ([DX-NARROW-WAIST]): `bus_client` already owns
# the one tested MQTT topic-filter matcher, and [CXC-SOB-ENDSTATE] has that
# module folding INTO this one — so depending on it here is the direction of
# travel, not a new coupling. A second hand-rolled `+`/`#` matcher is precisely
# the fork that drops messages with no error at all.
from composeio.bus_client import topic_matches as _topic_matches
# paho 1.x / 2.x construction lives in a pure helper module so code that must
# not import a transport (the launcher) can use it too; re-exported here.
from composeio.paho_compat import (new_paho_client, network_loop_state,  # noqa: E402,F401
                                   start_network_loop, stop_network_loop,
                                   last_logged_crash)

logger = logging.getLogger("composeio.transport.mqtt")

# QoS mapping by message type
_QOS_MAP = {
    MessageType.STATE: 1,
    MessageType.EVENT: 0,
    MessageType.CONFIG_PUSH: 1,
    MessageType.CONFIG_REQUEST: 1,
    MessageType.HEARTBEAT: 0,
    MessageType.DISCOVERY: 1,
    MessageType.TIME_SYNC: 0,
    MessageType.BINDING: 1,
}

# ---------------------------------------------------------------------------
# RETAIN, per spec/01 §6.2.2 [BP-MQTT-QOS] — THE OTHER COLUMN OF THE SAME TABLE
# ---------------------------------------------------------------------------
# `_QOS_MAP` above transcribed the QoS column and the Retain column was simply
# never written down, so `publish()` got no `retain` argument at all and paho's
# default `retain=False` applied to every message this stack has ever sent.
# Every "Retained: Yes" in the spec was false, including §2.1's core semantic of
# a state message — "new subscribers receive the last published state".
#
# The symptom reached the glass and was normalised rather than reported: "when a
# new thrust widget pops up, I have to wiggle the thrust levers for them to see
# any data." Wiggling the levers is a HUMAN-SUPPLIED RETAIN. Any symptom with a
# comfortable manual workaround is a defect that will never be filed.
#
# EVERY MessageType APPEARS HERE, including the two the spec table pre-dates, so
# that adding a type to the enum without deciding its retain semantics is a test
# failure rather than a silent inheritance of `False`. This is the same
# one-table discipline `MESSAGE_TYPE_WIRE_CODES` exists to enforce, adopted after
# four forked copies of that table silently relabelled types on the wire.
RETAIN_BY_TYPE: dict[MessageType, bool] = {
    MessageType.STATE: True,          # new subscribers get the last value
    MessageType.EVENT: False,         # transient; a retained press replays forever
    MessageType.CONFIG_PUSH: False,   # addressed to one module, not a standing fact
    MessageType.CONFIG_REQUEST: False,
    MessageType.HEARTBEAT: True,      # last status should be queryable
    MessageType.DISCOVERY: True,      # new participants need the device registry
    MessageType.TIME_SYNC: True,      # latest time beats reliability
    MessageType.BINDING: True,        # active bindings should be queryable
    # --- absent from the spec table (both post-date it) --------------------
    # NOT retained, and the asymmetry is deliberate: a wrongly-retained value
    # is a lie that PERSISTS in the broker and is served to every future
    # subscriber, while a wrongly-unretained one costs a single publish. An ACK
    # is a correlation response to one request; a LOG_ENTRY is one item of an
    # append-only stream, where retaining an arbitrary single entry is
    # meaningless.
    MessageType.ACK: False,
    MessageType.LOG_ENTRY: False,
}

#: Payload key carrying the Message Expiry Interval AS PUBLISHED, so a receiver
#: can compute `age = published - remaining`. It travels in the envelope rather
#: than being assumed from a shared constant because publisher and subscriber
#: are separate deployments that do not upgrade together.
#:
#: MEASURED 2026-08-15: it also crosses the VERSION boundary. A 3.1.1 subscriber
#: received a v5 client's retained publish with the payload byte-identical and
#: no `properties` attribute at all. The envelope survives the downgrade; the
#: property does not. That is the whole reason this is not solely a v5 property.
EXPIRY_KEY = "exp"


# ===========================================================================
# MQTT 5 — WHAT THE UPGRADE BUYS, AND WHAT WE DECIDED ABOUT EACH FEATURE
# ===========================================================================
# David: "Seems like we should upgrade to MQTT5."
#
# THIS TABLE IS THE ANSWER, and it lives in the code for the same reason
# `MESSAGE_TYPE_WIRE_CODES` and `RETAIN_BY_TYPE` do: a feature with no entry is a
# feature nobody decided about, and a decision that lives only in a commit
# message gets re-litigated from scratch by the next reader. A test asserts that
# every entry carries a status and a reason.
#
# ⛔ THE HEADLINE RISK, STATED FIRST. A SILENTLY DOWNGRADED CONNECTION IS WORSE
# THAN A REFUSED ONE — and this design gets the refusal for free rather than by
# effort: paho performs NO automatic fallback from v5 to 3.1.1. A broker too old
# for v5 answers the CONNECT with 0x84 (Unsupported Protocol Version) and the
# transport logs a failure. It never connects happily while dropping every
# property on the floor. `_on_connect` names the reason in words, because "rc=134"
# sends the reader to a spec table to learn the one thing they needed.
MQTT5_ADOPTION: dict[str, dict] = {
    "message_expiry_interval": {
        "status": "adopted",
        "why": "THE reason for the upgrade. The broker DECREMENTS it, so a "
               "retained value arrives carrying its own remaining staleness and "
               "`age = published - remaining` needs no clock agreement between "
               "publisher and subscriber — the property [D4] chose receiver-side "
               "ages for, since this fleet has no shared time base. Unavailable "
               "at 3.1.1, where PUBLISH properties do not exist at all.",
    },
    "will_delay_interval": {
        "status": "adopted",
        "why": "A Last Will is the only liveness signal that does not require "
               "the dead node to be alive enough to send it: the BROKER "
               "publishes it. Will Delay Interval is v5-only and is what stops a "
               "3-second Wi-Fi reconnect being announced as a death. Off by "
               "default — a will is a claim about a node's identity, and "
               "inventing one for every transport would plant a retained "
               "'offline' marker on a namespace the caller never asked to own.",
    },
    "reason_codes": {
        "status": "adopted",
        "why": "3.1.1 has five CONNACK codes and one DISCONNECT (none). v5 names "
               "the failure — unsupported protocol, not authorized, quota "
               "exceeded, server busy — which is the difference between a log "
               "line an operator can act on and a number they must look up.",
    },
    "session_expiry_interval": {
        "status": "declined",
        "why": "Set EXPLICITLY to 0 with clean_start=True rather than inherited "
               "from paho's MQTT_CLEAN_START_FIRST_ONLY default. A ComposeIO "
               "subscriber wants CURRENT STATE, which retain now delivers, not a "
               "replay of everything it missed. On a flaky RF link a persistent "
               "session turns a reconnect into a flood of superseded values, "
               "every one of which arrives looking live.",
    },
    "no_local": {
        "status": "adopted",
        "why": "ON by default, on every composeio/ subscription this transport "
               "makes. MEASURED WORKING 2026-08-15 against the live broker and "
               "again against a localhost mosquitto 2.1.2: noLocal=True echoed "
               "a client's own publish back 0 times, without it 1. It was "
               "deferred while loopback was unmeasured behaviour; it is the fix "
               "for the self-echo defect: a bus that exported and imported one "
               "namespace over MQTT ended a burst on a STALE value, because its "
               "own old echoes outran its bounded memory of what it had sent "
               "and were dispatched over the newer state (1100 sent, 587 final). "
               "A memory of what was sent always has an edge (a cap, a late "
               "echo), so the echo is removed instead. Not applied to FOREIGN "
               "channels: those are another protocol's topics, and never pass "
               "through the bus's self-echo memory. Where noLocal cannot be used "
               "the transport says so once and `echoes_own_sends` is True, so "
               "the bus's fingerprint fallback carries it (with its counted, "
               "logged limit). A 3.1.1-only broker refuses this transport's v5 "
               "CONNECT outright (0x84, measured), so there is no quiet 3.1.1 "
               "connection without noLocal.",
    },
    "retain_handling": {
        "status": "declined",
        "why": "Option 0 (send retained on every subscribe) is correct for us and "
               "is the default, so it is left alone. We reconnect with "
               "clean_start, so the subscription genuinely does not exist and a "
               "reconnecting console SHOULD be handed the current world — that is "
               "the wiggle-the-levers symptom staying fixed across a reconnect.",
    },
    "retain_as_published": {
        "status": "declined",
        "why": "RAP matters to BRIDGES that must preserve a message's original "
               "retain flag while forwarding. Our CAN-MQTT bridge re-derives "
               "retain from the message TYPE via `RETAIN_BY_TYPE`, which is the "
               "one table, so preserving an upstream flag would let a peer's "
               "opinion override our own table.",
    },
    "user_properties": {
        "status": "declined",
        "why": "Tempting home for `exp` and for freshness metadata, and rejected "
               "on measurement: a 3.1.1 subscriber receives NO properties at all "
               "(verified 2026-08-15), so anything carried there is invisible to "
               "the PubSubClient half of the fleet. The JSON envelope crosses the "
               "version boundary; properties do not.",
    },
    "topic_alias": {
        "status": "declined",
        "why": "The broker offers TopicAliasMaximum: 10. It trades a per-message "
               "byte saving for connection-scoped state that must be rebuilt on "
               "every reconnect and that makes a packet capture unreadable "
               "without the alias map. Our topics are ~40 bytes against payloads "
               "measured up to 110 KB; the saving is noise and the debuggability "
               "cost is not.",
    },
    "shared_subscriptions": {
        "status": "declined",
        "why": "$share load-balances a subscription across a consumer group. "
               "ComposeIO's model is BROADCAST — every module that cares sees "
               "every message — so a shared subscription would deliver each "
               "message to exactly one of N interested widgets, which is the "
               "opposite of the bus semantic. Also mutually exclusive with "
               "noLocal at the protocol level.",
    },
    "subscription_identifiers": {
        "status": "adopted",
        "why": "Every broker filter this transport subscribes carries its own "
               "identifier. Overlapping subscriptions (an exact name beside a "
               "pattern over it, or '*') make the broker send one copy of a "
               "publish per matching filter (mosquitto 2.1.2, measured), and a "
               "retained value is sent again only for a new filter, so only the "
               "identifier says which filter a copy is for: each copy goes to "
               "the subscribers of exactly those filters, once, and equal bytes "
               "never suppress a publish. The matcher (`_topic_matches`) still "
               "assigns each subscriber to its filter; the identifier routes "
               "copies, not names. A broker whose CONNACK says Subscription "
               "Identifiers Available = 0 gets subscriptions without them, one "
               "WARNING at connect, and every copy delivered as it comes.",
    },
    "request_response": {
        "status": "deferred",
        "why": "Response Topic + Correlation Data map exactly onto ComposeBus's "
               "request/announcement split, and onto the ACK type "
               "([BP-TYPE-ACK]) that already has a wire code. Genuinely "
               "attractive — and deliberately NOT taken in this change, because "
               "that idiom is implemented identically on CAN and UART, where no "
               "such property exists. Adopting it on MQTT alone would make ONE "
               "substrate's request/announcement structurally different from the "
               "others, which is the transport-agnosticism DP-CIO-6 exists for.",
    },
    "flow_control": {
        "status": "adopted",
        "why": "Not a switch — a constraint to respect. The broker declares "
               "ReceiveMaximum: 20, so at most 20 QoS>0 publishes are in flight "
               "and paho blocks beyond that. Worth naming because our largest "
               "payloads are ~110 KB at QoS 1: a burst of console sources can "
               "queue in the CLIENT, and that is a latency symptom with no log "
               "line.",
    },
    "maximum_packet_size": {
        "status": "adopted",
        "why": "MEASURED 2026-08-15: this broker declares NO MaximumPacketSize, "
               "so the v5 default (268,435,455 B) applies and our ~110 KB "
               "console payloads are safe. Named here because had it declared a "
               "small one, the broker would DISCARD oversized publishes — and a "
               "v5 publisher learns that only from a DISCONNECT reason code, "
               "which is exactly the silent-loss shape this repo keeps finding.",
    },
}

#: What the live broker ACTUALLY declared, with the date. Recorded so the next
#: reader does not re-measure, and — more usefully — so a CHANGE at the broker
#: shows up as a difference from a number rather than as a vibe.
MQTT5_BROKER_MEASURED = {
    "host": "mqtt-broker.local:1883",
    "measured": "2026-08-15",
    "connack_reason": "Success",
    "connack": {
        "ReceiveMaximum": 20,
        "TopicAliasMaximum": 10,
        # ABSENT, and each absence is load-bearing:
        #   MaximumPacketSize   -> v5 default 268435455 B; 110 KB payloads OK
        #   RetainAvailable     -> retain permitted (a 0 would forbid it)
        #   MaximumQoS          -> QoS 2 available
        #   SessionExpiryInterval -> our requested 0 was accepted as sent
    },
    "interop": {
        "v5_publisher_to_v311_subscriber":
            "DELIVERED, payload byte-identical, NO properties attribute",
        "v311_publisher_to_v5_subscriber":
            "DELIVERED retained, MessageExpiryInterval=None -> UNDATABLE",
        "no_local_true": "own publish echoed 0 times",
        "no_local_false": "own publish echoed 1 time",
    },
}

#: ⛔ WHO IN THIS FLEET CANNOT SPEAK v5, measured from the source tree.
#:
#: Arduino **PubSubClient** implements MQTT 3.1.1 ONLY and has no v5 path at all.
#: It is used by `firmware/reactive_core/src/controller_main.cpp` and
#: `firmware/esp32_mqtt_client` — and `reactive_core` is THE THROTTLE, the
#: fleet's most-watched publisher. ESP-IDF's `esp-mqtt` (`cyd/src/bus_mqtt.cpp`)
#: CAN speak v5 but only via the `esp_mqtt5_*` API with CONFIG_MQTT_PROTOCOL_5;
#: today it is built at 3.1 and publishes retain=0.
#:
#: THE CONSEQUENCE, AND IT IS NOT COSMETIC: a retained value from any of these
#: carries no Message Expiry Interval, so its age is UNKNOWN — permanently, not
#: pending an upgrade. `_annotate_age` returns None there rather than 0.0, which
#: is the correct and the only honest answer: the subscriber getting smarter must
#: not make an undatable value look fresh.
#:
#: NOTHING BREAKS ON THE WIRE. The broker translates between versions in both
#: directions (measured above), so a v5 publisher and a 3.1.1 subscriber
#: interoperate and vice versa. What is lost is the AGE, not the message.
MQTT5_NON_V5_PEERS = (
    "firmware/reactive_core (Arduino PubSubClient — 3.1.1 only, no v5 path)",
    "firmware/esp32_mqtt_client (Arduino PubSubClient — 3.1.1 only)",
    "cyd/src/bus_mqtt.cpp (ESP-IDF esp-mqtt, built at 3.1; v5 available via "
    "esp_mqtt5_* + CONFIG_MQTT_PROTOCOL_5)",
)

#: v5 CONNACK reason codes worth naming in a log line rather than printing raw.
#: An operator reading "rc=134" learns nothing; "unsupported protocol version"
#: tells them the broker is too old for what this build now requires.
MQTT5_CONNACK_REASONS = {
    0x00: "success",
    0x81: "malformed packet",
    0x82: "protocol error",
    0x83: "implementation specific error",
    0x84: "unsupported protocol version — this broker cannot speak MQTT 5, and "
          "paho does NOT downgrade. Either upgrade the broker or this client "
          "loses the age contract entirely",
    0x85: "client identifier not valid",
    0x86: "bad user name or password",
    0x87: "not authorized",
    0x88: "server unavailable",
    0x89: "server busy",
    0x8A: "banned",
    0x8C: "bad authentication method",
    0x90: "topic name invalid",
    0x95: "packet too large",
    0x97: "quota exceeded",
    0x99: "payload format invalid",
    0x9A: "retain not supported — RETAIN_BY_TYPE cannot be honoured here and "
          "every late subscriber is back to wiggling the levers",
    0x9B: "QoS not supported",
    0x9C: "use another server",
    0x9D: "server moved",
    0x9F: "connection rate exceeded",
}


def _publish_properties(expiry_s: int):
    """An MQTT 5 PUBLISH property bag carrying `MessageExpiryInterval`.

    paho is imported LAZILY here, matching the rest of this module and
    `bus_client`: paho is an optional runtime dependency and importing it at
    module scope would make every consumer of `BusMessage` require it.
    Returns None if paho is unavailable — the publish still happens, it simply
    carries no age, and the receive side already treats a missing expiry as
    UNKNOWN rather than fresh.
    """
    try:
        from paho.mqtt.properties import Properties
        from paho.mqtt.packettypes import PacketTypes
    except ImportError:                                     # pragma: no cover
        return None
    props = Properties(PacketTypes.PUBLISH)
    props.MessageExpiryInterval = expiry_s
    return props


def _subscribe_properties(subscription_id: int):
    """An MQTT 5 SUBSCRIBE property bag carrying `SubscriptionIdentifier`, or
    None if paho is unavailable (the subscription is then made without one)."""
    try:
        from paho.mqtt.properties import Properties
        from paho.mqtt.packettypes import PacketTypes
    except ImportError:                                      # pragma: no cover
        return None
    props = Properties(PacketTypes.SUBSCRIBE)
    props.SubscriptionIdentifier = int(subscription_id)
    return props


def _connect_properties():
    """An MQTT 5 CONNECT property bag declaring a NON-persistent session.

    Returns None if paho is unavailable, matching `_publish_properties`: the
    connect still happens and simply takes the broker's defaults.
    """
    try:
        from paho.mqtt.properties import Properties
        from paho.mqtt.packettypes import PacketTypes
    except ImportError:                                      # pragma: no cover
        return None
    props = Properties(PacketTypes.CONNECT)
    props.SessionExpiryInterval = 0
    return props


def _will_properties(delay_s: int):
    """A WILLMESSAGE property bag carrying `WillDelayInterval` (v5 only)."""
    try:
        from paho.mqtt.properties import Properties
        from paho.mqtt.packettypes import PacketTypes
    except ImportError:                                      # pragma: no cover
        return None
    props = Properties(PacketTypes.WILLMESSAGE)
    props.WillDelayInterval = int(delay_s)
    return props


#: the clock the connect-failure log throttle AND the retained-replay cache
#: ([CXC-SOB-RETAINED-REASSERT-ON-RECONNECT]: entry age, remaining expiry) read;
#: a module attribute so a test can drive it without sleeping.
_monotonic = time.monotonic


def _broker_host_error(host) -> "str | None":
    """Why `host` can never resolve, or None if it might.

    No I/O. `socket.getaddrinfo` encodes a str host with the idna codec, so a
    host that idna rejects (an empty label as in `bad..host`, a label over 63
    characters) raises UnicodeError INSIDE paho's loop thread. paho 1.6.1
    catches only OSError there, so the thread dies with nothing counted and
    nothing in health(). Checking the same codec here turns that into a loud,
    recorded config error.
    """
    if not isinstance(host, str) or not host.strip():
        return f"invalid broker host {host!r}: empty"
    try:
        host.encode("idna")
    except UnicodeError as exc:
        return f"invalid broker host {host!r}: {exc}"
    return None


def _connack_reason(rc) -> str:
    """Render a v5 CONNACK reason code as words an operator can act on.

    `rc=134` sends a reader to a spec table to learn the one thing they needed;
    "unsupported protocol version" tells them the broker is too old for what this
    build requires. Accepts paho's `ReasonCodes` or a bare int, because 3.1.1
    delivers the latter and this must not raise while reporting a failure.
    """
    try:
        code = int(rc)
    except (TypeError, ValueError):
        code = getattr(rc, "value", None)
    text = MQTT5_CONNACK_REASONS.get(code)
    if text is None:
        return f"rc={rc!r}"
    return f"0x{code:02X} ({code}) {text}"


def connect_with_backoff(client, host, port, *, keepalive=60, min_delay=None,
                         max_delay=None, **connect_kwargs) -> None:
    """Start ``client`` connecting to ``host:port`` and keep it trying.

    The sequence ``MQTTTransport.start()`` has used since PR #16, factored out
    so ``bus_client`` runs the same one instead of a copy: bounded backoff via
    ``reconnect_delay_set`` (defaults: ``MQTTTransport.RECONNECT_MIN_DELAY_S`` /
    ``RECONNECT_MAX_DELAY_S``, read at call time), then ``connect_async`` (which
    records the target and does no I/O) and ``paho_compat.start_network_loop``
    (the supervised loop, [CXC-SOB-NETWORK-LOOP-SURVIVES]). The loop thread
    makes the first attempt and every later one, so "broker down at start" and
    "broker dropped mid-run" are the same case and neither raises to the
    caller. The caller re-subscribes in ``on_connect``: a ``subscribe()`` made
    before the CONNACK is not sent (paho returns MQTT_ERR_NO_CONN with no socket).

    Raises only for a malformed target or an unusable client, never for an
    unreachable broker. ``connect_kwargs`` (for example ``clean_start``,
    ``properties``) pass through to ``connect_async`` untouched.
    """
    if min_delay is None:
        min_delay = MQTTTransport.RECONNECT_MIN_DELAY_S
    if max_delay is None:
        max_delay = MQTTTransport.RECONNECT_MAX_DELAY_S
    client.reconnect_delay_set(min_delay=min_delay, max_delay=max_delay)
    client.connect_async(host, port, keepalive=keepalive, **connect_kwargs)
    # The supervised loop, never paho's loop_start: it survives any exception
    # and marks the link down ([CXC-SOB-NETWORK-LOOP-SURVIVES]).
    start_network_loop(client, name=f"{host}:{port}", min_delay=min_delay,
                       max_delay=max_delay)


def outage_log_level(link, client) -> int:
    """ERROR, or WARNING when this outage already has its loud line.

    One loud line per outage ([CXC-SOB-NETWORK-LOOP-SURVIVES]): if the
    supervised loop logged a crash (at ERROR) after the link's last successful
    connect, the connect-failed line for the same outage is a WARNING."""
    crashed = last_logged_crash(client) if client is not None else None
    if crashed is not None and (link.last_success is None
                                or crashed >= link.last_success):
        return logging.WARNING
    return logging.ERROR


#: exceptions that mean the message can NEVER be sent, whether raised by
#: serialising it or by the client's publish ([CXC-SOB-HQ-R3-PERMANENT]).
#: Every other `Exception` is transient. `UnserialisableValue` is a TypeError.
_PERMANENT_ERRORS = (TypeError, ValueError, OverflowError, RecursionError)

#: outcomes of one attempt to publish the front message of the held queue.
_SENT = "sent"
_DROPPED_PERMANENT = "dropped-permanent"
_DROPPED_TRANSIENT = "dropped-transient"
_FAILED = "failed"


class _DeferringLock:
    """A re-entrant lock that holds back the log lines written while it is held.

    A log handler is user code: it may publish on the bus, or wait on another
    thread that does. A line written while this lock is held would then run
    that code with the lock held. So a line logged through `log()` by a thread
    that holds the lock is kept in a per-thread list and written when that
    thread's OUTERMOST hold ends, after the lock is released. A thread that
    does not hold the lock logs at once.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._tls = threading.local()

    def _state(self):
        tls = self._tls
        if not hasattr(tls, "depth"):
            tls.depth = 0
            tls.lines = []
        return tls

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        got = self._lock.acquire(blocking, timeout)
        if got:
            self._state().depth += 1
        return got

    def release(self) -> None:
        self._lock.release()
        tls = self._state()
        tls.depth -= 1
        if tls.depth == 0 and tls.lines:
            lines, tls.lines = tls.lines, []
            for lg, level, text in lines:
                self._emit(lg, level, text)

    def held_by_me(self) -> bool:
        """The calling thread holds the lock (also when a signal handler that
        interrupted the holder asks)."""
        return self._lock._is_owned()

    def wait_free(self, timeout: float) -> bool:
        """Wait until no other thread holds the lock. -> False at the timeout.
        At once for a thread that holds it. It keeps nothing and writes no
        deferred line, so a signal handler may call it."""
        if not self._lock.acquire(timeout=timeout):
            return False
        self._lock.release()
        return True

    def __enter__(self) -> "_DeferringLock":
        self.acquire()
        return self

    def __exit__(self, *exc) -> bool:
        self.release()
        return False

    def log(self, lg, level: int, text: str) -> None:
        tls = self._state()
        if tls.depth > 0:
            tls.lines.append((lg, level, text))
        else:
            self._emit(lg, level, text)

    @staticmethod
    def _emit(lg, level: int, text: str) -> None:
        try:
            lg.log(level, text)
        except Exception:                                    # noqa: BLE001
            pass     # a failing handler must not break the publish path


class _DeferredLog:
    """The `log` a `LinkHealth` writes to, routed through a `_DeferringLock`."""

    def __init__(self, lg, lock: _DeferringLock):
        self._lg = lg
        self._lock = lock

    def log(self, level: int, text: str) -> None:
        self._lock.log(self._lg, level, text)


class LinkHealth:
    """The connection state of one MQTT link, and its failure log, in ONE place.

    Used by `MQTTTransport` and by `bus_client`, so an outage reads the same
    through either: `connected`, `connect_failures` (consecutive failed
    attempts since the last success), `last_error`, and `last_success`
    (wall-clock epoch seconds of the last successful CONNACK, None if never).
    `health(started=, pending=)` builds the ONE health() structure both
    expose, so the two key sets cannot drift apart.

    LOGGING. The first failure of each KIND is logged at once, at the level the
    caller gives (ERROR for a failed connect), and names `target`, the broker
    host:port as configured. Repeats are thinned: one summary line, with the
    counts, when the consecutive-failure count reaches a number in
    `repeat_at_attempts`, or when `summary_every_s` (default
    SUMMARY_EVERY_S, 600 s, for both users) has passed since that kind was
    last reported. `repeat_level` sets the summary's level (None: the
    first line's level). The counts are never thinned. A success clears the
    throttle, so a new outage always logs its first line, and `record_success`
    returns how many attempts had failed so the caller can log the recovery.

    The clock is this module's `_monotonic`, read at each call, so tests can
    drive it.
    """

    #: the one summary interval for repeated failures (MQTTTransport's
    #: FAILURE_LOG_SUMMARY_S is this value).
    SUMMARY_EVERY_S = 600

    def __init__(self, target: str, *, log, summary_every_s: float = SUMMARY_EVERY_S,
                 repeat_level=None, repeat_at_attempts=()):
        self.target = target
        self.connected = False
        self.failures = 0
        self.last_error: "str | None" = None
        self.last_success: "float | None" = None
        self.log = log
        self.summary_every_s = summary_every_s
        self.repeat_level = repeat_level
        self.repeat_at_attempts = frozenset(repeat_at_attempts)
        #: kind -> [monotonic time of the last line, repeats since it]
        self.fail_log: dict[str, list] = {}

    def throttled_log(self, level: int, kind: str, first_line: str,
                      summary: str, extra=None) -> None:
        now = _monotonic()
        state = self.fail_log.get(kind)
        if state is None:
            self.log.log(level, first_line)
            self.fail_log[kind] = [now, 0]
            return
        state[1] += 1
        if (self.failures in self.repeat_at_attempts
                or now - state[0] >= self.summary_every_s):
            self.log.log(
                self.repeat_level if self.repeat_level is not None else level,
                f"{summary}: {state[1]} more since the last report, "
                f"{self.failures} failed attempts in total"
                f"{extra() if extra else ''}")
            state[0], state[1] = now, 0

    def record_failure(self, kind: str, first_line: str, summary: str,
                       level: int = logging.ERROR, extra=None) -> None:
        """One failed attempt: count it, keep the reason, log it thinned."""
        self.connected = False
        self.failures += 1
        self.last_error = kind
        self.throttled_log(level, kind, first_line, summary, extra)

    def record_success(self) -> int:
        """A successful CONNACK. -> the number of attempts that had failed."""
        before = self.failures
        self.connected = True
        self.failures = 0
        self.last_error = None
        self.last_success = time.time()
        self.fail_log.clear()
        return before

    def snapshot(self) -> dict:
        return {
            "connected": self.connected,
            "broker": self.target,
            "connect_failures": self.failures,
            "last_error": self.last_error,
            "last_success": self.last_success,
        }

    def health(self, *, started: bool, pending, pending_dropped,
               retained_cached=None, retained_replayed=None,
               loop_alive=None, loop_crashes=None,
               send_dropped_permanent=None, send_dropped_transient=None) -> dict:
        """The health() structure of MQTTTransport and bus_client, key for key.

        `pending` is how many messages are held for the first (or next)
        connect; `pending_dropped` is how many messages were dropped while
        the link was down since the queue was last flushed: older held ones at
        the cap ([CXC-SOB-PRE-START-HOLD]) plus every `hold=False` message,
        which is dropped instead of held (`BusMessage.hold`). Both are None for a link that keeps no
        queue (bus_client). `retained_cached` is how many retained STATE topics
        the transport holds for replay on reconnect and `retained_replayed` how
        many the most recent connect replayed
        ([CXC-SOB-RETAINED-REASSERT-ON-RECONNECT]); both None on bus_client,
        which keeps no cache. The keys are always present so the two builders
        stay key for key identical.

        `loop_alive` is whether the paho network thread is running and
        `loop_crashes` how many exceptions its supervisor caught
        ([CXC-SOB-NETWORK-LOOP-SURVIVES]); both None when the client cannot
        say (not built by `new_paho_client`). A DEAD loop forces `connected`
        to False whatever the link flag says: a crashed thread runs no
        `on_disconnect`, so the flag alone would keep reading True for a
        socket that is gone (seen on the live console, 2026-11-29).

        `send_dropped_permanent` and `send_dropped_transient` count messages
        lost to a failed send, since construction and never reset
        ([CXC-SOB-HQ-R3-PERMANENT], [CXC-SOB-HQ-R4-TRANSIENT]); None on
        bus_client, which keeps no queue.
        """
        snap = self.snapshot()
        if loop_alive is False:
            snap["connected"] = False
        return {**snap, "started": started, "pending": pending,
                "pending_dropped": pending_dropped,
                "retained_cached": retained_cached,
                "retained_replayed": retained_replayed,
                "loop_alive": loop_alive, "loop_crashes": loop_crashes,
                "send_dropped_permanent": send_dropped_permanent,
                "send_dropped_transient": send_dropped_transient}


def _reason_value(code) -> int:
    """A SUBACK reason code (paho's ReasonCodes, or 3.1.1's granted-QoS int) as an int."""
    try:
        return int(getattr(code, "value", code))
    except (TypeError, ValueError):
        return 0x80


def _subscription_ids(mqtt_msg) -> list:
    """The MQTT 5 Subscription Identifiers an arrived copy carries ([] for none)."""
    props = getattr(mqtt_msg, "properties", None)
    ids = getattr(props, "SubscriptionIdentifier", None) if props is not None else None
    if ids is None:
        return []
    return list(ids) if isinstance(ids, (list, tuple)) else [ids]


class _SubscriptionRoutes:
    """Each broker filter this transport subscribes: its MQTT 5 subscription
    identifier, the bus subscription it serves, and the routing of an arrived
    copy by the identifiers it carries. See MQTT5_ADOPTION["subscription_identifiers"].

    MQTT 5 §3.3.4: a client whose subscriptions overlap gets one copy of a
    publish per matching subscription, each carrying that subscription's
    identifier, or one copy carrying all of them (mosquitto 2.1.2 sends one
    per filter, measured). A retained value is sent again only for the
    subscription just made. So the identifier, and only the identifier, says
    which filter a copy is for, and a copy goes to the subscribers of exactly
    those filters. `_topic_matches` still assigns each subscriber to its
    filter; the identifier routes copies, not names.

    NO FILTER IS EVER UNSUBSCRIBED, as before identifiers: an exact name's filter
    stays because the bus keeps its names, and a pattern's because the bus only
    stops calling a pattern whose last subscriber left. So a filter keeps its
    identifier for the life of the transport, and a pattern subscribed again
    needs no new filter and is sent no retained copy.

    THE BUS'S OWN COPY. The bus's consumers that belong to no one subscription
    (freshness, events, on_message monitors) are attached to the OLDEST live
    filter that matches the topic: the lowest identifier, since an identifier
    is never reused and a newer filter always has a higher one. A publish comes
    once for that filter; a retained value re-sent for a newer subscription
    does not. A filter the broker refused is never the owner (nothing would
    ever arrive for it).

    Every field is read and written under the transport's `_pending_lock`.
    """

    #: the largest identifier MQTT 5 allows (a Variable Byte Integer, never 0)
    MAX_ID = 268435455

    def __init__(self):
        self.ids: dict[str, int] = {}
        self.by_id: dict[int, str] = {}
        #: filter -> the bus subscription it serves: an exact name or a pattern
        self.keys: dict[str, str] = {}
        #: the filters that are not one exact name's (patterns, `_bus/#`)
        self.wide: set[str] = set()
        #: filters subscribed on this connection, and those the broker refused
        self.live: set[str] = set()
        self.refused: set[str] = set()
        #: SUBSCRIBE packet id -> filter, until its SUBACK
        self.pending: dict[int, str] = {}
        self._next = 1

    def add(self, flt: str, key: "str | None" = None, wide: bool = False) -> int:
        """The identifier of `flt`, given at its first use and kept for the life of the transport."""
        sid = self.ids.get(flt)
        if sid is None:
            while self._next in self.by_id:
                self._next = self._next % self.MAX_ID + 1
            sid = self._next
            self._next = self._next % self.MAX_ID + 1
            self.ids[flt], self.by_id[sid] = sid, flt
        if key is not None:
            self.keys[flt] = key
        if wide:
            self.wide.add(flt)
        return sid

    def new_connection(self) -> None:
        """A fresh session (clean start): nothing is subscribed or refused yet."""
        self.live.clear()
        self.refused.clear()
        self.pending.clear()

    def route(self, topic: str, exact_filter: str, ids) -> tuple:
        """-> (the bus subscriptions this copy is for, whether it is the bus's own copy)."""
        matched = [f for f in (self.by_id.get(i) for i in ids)
                   if f is not None and _topic_matches(f, topic)]
        keys = frozenset(self.keys[f] for f in matched if f in self.keys)
        owner = self._owner(topic, exact_filter)
        return keys, (owner in matched) if owner is not None else bool(matched)

    def _owner(self, topic: str, exact_filter: str) -> "str | None":
        candidates = [f for f in self.wide if _topic_matches(f, topic)]
        if exact_filter in self.ids:
            candidates.append(exact_filter)
        candidates = [f for f in candidates
                      if f in self.live and f not in self.refused]
        return min(candidates, key=self.ids.__getitem__, default=None)


class MQTTTransport(ActuationAllowMixin, Transport):
    """MQTT transport binding using paho-mqtt.

    composebus 0.1.6: kind `mqtt`; takes the operator's `actuation_allow`;
    declares LINK-MQTT (rate_limited False, max_payload_bytes the smaller of
    the protocol maximum and a configured value, an optional configured send
    rate); drops and counts in `malformed` an envelope the kernel refuses for
    its gw, ttl_ms or present_at; removes present_at on arrival (its link does
    not declare clock_shared True) and counts `present_at_degraded`.
    """

    kind = "mqtt"

    def __init__(
        self,
        broker: str = "localhost",
        port: int = 1883,
        client_id: str = "composeio",
        username: str | None = None,
        password: str | None = None,
        topic_prefix: str = "composeio",
        refresh_intervals: dict[str, float] | None = None,
        no_local: bool = True,
        will_namespace: str | None = None,
        will_value=None,
        will_delay_s: int = 0,
        **kwargs,
    ):
        """Keyword-only, besides the parameters above: `max_send_msgs_per_s`
        and `max_payload_bytes` (None by default), the link's configured send
        rate and payload size, taken here; and the base keywords
        `transport_id` and `actuation_allow`, which go on to the bases that
        declare them (ActuationAllowMixin, Transport). Any other keyword
        raises TypeError there."""
        max_send_msgs_per_s = kwargs.pop("max_send_msgs_per_s", None)
        max_payload_bytes = kwargs.pop("max_payload_bytes", None)
        super().__init__(**kwargs)
        payload_cap = (MQTT_MAX_PAYLOAD_BYTES if max_payload_bytes is None
                       else min(MQTT_MAX_PAYLOAD_BYTES, max_payload_bytes))
        self.profile = TransportProfile.bridge(
            FarSide.FULL_PEER,
            link=LinkDeclaration(
                max_payload_bytes=payload_cap,
                max_send_msgs_per_s=max_send_msgs_per_s,
                retains_state=True,
                rate_limited=False,
            ))
        #: Envelopes dropped because the kernel refused their gw, ttl_ms or
        #: present_at ([REQ-TRANSPORT-MALFORMED-ENVELOPE]).
        self.malformed = 0
        #: Arrivals whose present_at was removed by the link's time relation.
        self.present_at_degraded = 0
        #: v5 NoLocal on every composeio/ subscription this transport makes:
        #: the broker never returns this client's own publishes. See
        #: MQTT5_ADOPTION["no_local"]. ON by default; False restores loopback.
        self._no_local = no_local
        #: v5 Last Will. `will_delay_s` is the Will Delay Interval, which is
        #: v5-only and is what separates "this node died" from "this node's
        #: Wi-Fi blinked".
        self._will_namespace = will_namespace
        self._will_value = will_value
        self._will_delay_s = will_delay_s
        #: namespace -> DECLARED refresh interval in seconds, used to derive a
        #: retained message's expiry. Injected rather than read from the bus so
        #: this transport keeps knowing nothing about `Namespace`.
        #:
        #: EMPTY TODAY, AND HONESTLY SO. [D4] ratified a YAML-declarable
        #: freshness contract but nothing declares one yet — `Namespace` carries
        #: no refresh/max-age/timeout field at all. This is the seam that
        #: contract plugs into when it lands; until then every namespace takes
        #: the horizon below.
        self._refresh_intervals: dict[str, float] = dict(refresh_intervals or {})
        self._broker = broker
        self._port = port
        self._client_id = client_id
        self._username = username
        self._password = password
        self._topic_prefix = topic_prefix
        self._client = None
        # The one queue lock ([CXC-SOB-IF-QUEUE-LOCKING], below). Created
        # first because the link's log goes through it.
        self._pending_lock = _DeferringLock()
        #: connected flag, consecutive failed connect attempts since the last
        #: CONNACK Success (counted from paho's on_connect_fail, so an outage
        #: is a NUMBER a health check can read, not a log line nobody does),
        #: last error, last success, and the failure-log throttle. Shared with
        #: `bus_client` through `LinkHealth`; the `_connected`,
        #: `_connect_failures`, `_last_connect_error` and `_fail_log`
        #: properties below read and write it.
        self._link = LinkHealth(f"{broker}:{port}",
                                log=_DeferredLog(logger, self._pending_lock),
                                summary_every_s=self.FAILURE_LOG_SUMMARY_S)
        self._subscribers: dict[str, list[Callable[[BusMessage], None]]] = defaultdict(list)
        self._all_subscribers: list[Callable[[BusMessage], None]] = []
        # [CXC-FL-PATTERN] wildcard topic filters (deduped), re-subscribed
        # on every (re)connect like the exact-namespace set.
        self._pattern_topics: set[str] = set()
        # A scene publishes its first _bus/time
        # tick and its namespace echoes within ~300ms of start(), BEFORE paho's
        # connect callback lands — those sends were logged as "not connected,
        # dropping" and genuinely lost.  Hold them briefly instead and flush on
        # connect: the outbound path becomes order-preserving across the
        # connect boundary rather than lossy at exactly the moment a peer
        # announces itself.  Bounded, so an unreachable broker can't grow it.
        self._pending: list[BusMessage] = []
        #: messages dropped while the link was down since the last flush: the
        #: oldest held ones at the cap, PLUS every `hold=False` message, which
        #: is never held at all (`BusMessage.hold`). `_pending_unheld` is the
        #: second part alone, so the flush can tell a cap overflow (a WARNING)
        #: from the designed drop of stale-worthless ticks (not one).
        self._pending_dropped = 0
        self._pending_unheld = 0
        # [CXC-SOB-PRE-START-HOLD] `_pending` is appended from every source
        # thread that publishes on the injected bus, and flushed on paho's
        # network thread. This lock makes "check the link, then hold" in
        # `send()` and "mark connected, then flush" in `_on_connect()` each
        # one step. Without it a send could see "not connected", lose the CPU,
        # and append to the fresh list AFTER the flush swapped the old one
        # out: the message then sits held while the link is up, and the
        # sender's next message goes out ahead of it. Nothing that can block
        # on the network is called with it held from a source thread.
        # Re-entrant because the connect path logs while holding it, and a
        # log handler that publishes on the bus would re-enter `send()` on
        # the same thread: a plain Lock would deadlock paho's thread there.
        #
        # Held by `send()`, the connect callback, a flush and the retry
        # ([CXC-SOB-IF-QUEUE-LOCKING]). A message stays in `_pending` while it
        # is being published, so `health()["pending"]` never reads low. No log
        # line is written with it held: `_DeferringLock` writes them after
        # the outermost release.
        self._send_dropped_permanent = 0
        self._send_dropped_transient = 0
        #: attempt state of the FRONT message only: only the front message is
        #: ever attempted, so one count and one flag are enough. Both reset
        #: when the front leaves the queue (published, dropped or shed).
        self._front_attempts = 0
        self._front_warned = False
        #: the front message is being published (it is never shed at the cap).
        self._inflight = False
        #: monotonic time before which the retry thread attempts nothing; set
        #: from the last failed attempt, so a burst of sends cannot move it.
        self._next_attempt_at = 0.0
        #: set by `stop()`, cleared by `start()`; no retry runs while set.
        self._stopped = False
        #: the retry threads and their stop events. `_retry_active` is the one
        #: that may still attempt; a retired one is only finishing its log
        #: lines. `_retry_ctl` guards the dict; it may be taken with the queue
        #: lock held, never the other way round. Re-entrant, because a signal
        #: handler that calls `stop()` may interrupt the thread that holds it.
        self._retry_ctl = threading.RLock()
        self._retry_threads: dict = {}
        self._retry_active = None
        # [CXC-SOB-RETAINED-REASSERT-ON-RECONNECT] the last STATE payload this
        # transport sent per retained topic, replayed on every (re)connect so a
        # broker that lost its retained store is healed without waiting for a
        # source to change. A last-value MAP (one entry per topic, replaced by
        # the next send), not a queue: it holds nothing waiting to go out and
        # has no ordering contract. Read and written under `_pending_lock`.
        # topic -> {payload, qos, expiry, sent_at (monotonic), identity}
        self._retained_cache: dict[str, dict] = {}
        self._retained_replayed = 0
        # FOREIGN channel filter -> callbacks. Re-subscribed on every
        # (re)connect exactly like `_subscribers` and `_pattern_topics`; a
        # foreign subscription that silently failed to survive a reconnect
        # would take the human's channel down with no error.
        self._foreign_subs: dict[str, list] = {}
        # [CXC-SOB-LOG-NOISE-CALIBRATION] namespaces already reported as
        # oversized. Bounded by the number of DISTINCT namespaces that actually
        # cross LARGE_PAYLOAD_WARN_BYTES — a handful, not a function of the
        # publish rate — so it is deliberately uncapped: a cap would silently
        # re-arm the storm for whichever namespace got evicted.
        self._large_payload_warned: set[str] = set()

    #: how many pre-connect messages to hold before dropping the OLDEST.
    #: A scene's startup burst is a handful; this is slack, not a buffer.
    PENDING_MAX = 64

    #: a held message is dropped at its FLUSH_RETRY_MAX_ATTEMPTS-th counted
    #: failed publish, and a failed message is not tried again within
    #: FLUSH_RETRY_INTERVAL_S seconds, except at a connect
    #: ([CXC-SOB-IF-RETRY-POLICY]). Read each time they are used, so a test
    #: may set them on the class or on one instance.
    FLUSH_RETRY_MAX_ATTEMPTS = 5
    FLUSH_RETRY_INTERVAL_S = 1.0

    #: how long `stop()` waits for a retry thread that is publishing.
    STOP_JOIN_TIMEOUT_S = 10.0

    #: paho's reconnect backoff, in seconds: the first retry after RECONNECT_
    #: MIN_DELAY_S, doubling to a cap of RECONNECT_MAX_DELAY_S, reset on a
    #: successful CONNACK. paho's default cap is 120 s; 30 s is chosen because
    #: the cap IS the worst-case time from "broker back" to "bus back", and
    #: 30 s keeps that inside one Docker HEALTHCHECK interval, while one TCP
    #: attempt per 30 s per client is no load on a broker that is coming back
    #: up. Retained state means a late reconnect still receives the current
    #: world, so nothing is gained by hammering faster than 1 s.
    RECONNECT_MIN_DELAY_S = 1
    RECONNECT_MAX_DELAY_S = 30

    #: repeated IDENTICAL connect failures are logged once, then summarised
    #: at most once per this many seconds. A new kind of failure is logged at
    #: once. The count in health() is never thinned.
    FAILURE_LOG_SUMMARY_S = LinkHealth.SUMMARY_EVERY_S

    #: Message Expiry Interval for a retained message whose namespace declares
    #: NO refresh interval. 24 hours.
    #:
    #: WHY LONG, WHEN THE POINT IS TO LIMIT STALENESS. The instinct is to make
    #: this short so stale values self-delete. That instinct is wrong here, and
    #: the throttle is the case that shows why: `controller_main.cpp` gates
    #: emission on BOTH a sample clock and a deadband against the last EMITTED
    #: value — "quiet-bus by construction". So the fleet's most-watched
    #: namespace is event-driven and ABSOLUTELY SILENT at rest, by design. A
    #: short expiry would delete its retained value during perfectly normal
    #: silence and reproduce the exact symptom retain is being added to fix.
    #:
    #: SO HONESTY IS SUPPLIED BY AGE, NOT BY DELETION. A long horizon WITH an
    #: exact age is truthful — the subscriber gets the last known value and is
    #: told precisely how old it is, then applies its own policy. A short
    #: horizon WITHOUT an age is the lie. Deleting data is not what makes
    #: retain safe; DATING it is.
    RETAIN_EXPIRY_DEFAULT_S = 86400

    def declare_refresh_intervals(self, intervals: dict[str, float]) -> None:
        """Accept [D4]'s declared cadences from the bus. See the base class.

        MERGED, not replaced: a caller may have injected intervals at
        construction (a deployment overriding a namespace's default cadence),
        and a bus start-up that wiped those would silently revert the override.
        """
        self._refresh_intervals.update(intervals)

    def _expiry_for(self, message: BusMessage) -> int:
        """Message Expiry Interval, in whole seconds, for a retained publish.

        Where a namespace DECLARES a refresh interval, the expiry is [D4]'s
        staleness timeout: 3x the interval, floored at interval + 100 ms (3x is
        a J1939 CONVENTION, not a requirement). Setting the expiry TO the
        staleness timeout composes the two mechanisms exactly — the broker
        drops the retained copy at the same instant the freshness contract
        would declare it stale, so a value that would arrive already-expired is
        never delivered at all.

        Where nothing is declared, the horizon applies and the age carries the
        truth instead. See `RETAIN_EXPIRY_DEFAULT_S`.
        """
        return self._expiry_for_namespace(message.namespace)

    def _expiry_for_namespace(self, namespace: str) -> int:
        """The one place a namespace's retained expiry is computed; both
        `_expiry_for` (what goes on the wire) and `retain_horizon_s` (what a
        source reads) call it, so they cannot disagree."""
        interval = self._refresh_intervals.get(namespace)
        if interval is None:
            return self.RETAIN_EXPIRY_DEFAULT_S
        timeout = max(3.0 * interval, interval + 0.1)
        return max(1, math.ceil(timeout))

    def retain_horizon_s(self, namespace: str) -> float | None:
        """H for `namespace`: exactly the expiry a retained publish of it
        carries ([CXC-SOB-RETAINED-REASSERT-WITHIN-HORIZON])."""
        return float(self._expiry_for_namespace(namespace))

    #: DP-CIO-18's 256-byte guideline is a DESIGN guideline for constrained
    #: substrates (CAN frames, a UART line), not a runtime alarm for MQTT.
    #: [SPEC:CXC-SOURCES-ON-BUS] [CXC-SOB-LOG-NOISE]: routing the Intelligence
    #: Console's 20 data sources through the bus puts KILOBYTE payloads on this
    #: path routinely — transcript narration, the deliverable ledger, the
    #: agents/skills arrays, the defect roll-up, the projects report. At the old
    #: 256-byte WARNING threshold that is hundreds of warnings a minute, which
    #: buries the LOUD failures this arc depends on being visible (a declared-
    #: scope conflict, a transport degrading to local-only). A warning that
    #: fires constantly is a warning nobody reads.
    #:
    #: So the guideline is still CHECKED and still LOGGED, and WARNING is
    #: reserved for a genuine runaway.
    #:
    #: A module CONSTANT, deliberately not a per-call argument: a per-call knob
    #: would let one noisy call site opt out and would have to be threaded
    #: through every publisher — the fork-divergence shape [DX-NARROW-WAIST]
    #: exists to prevent.
    GUIDELINE_PAYLOAD_BYTES = 256

    #: [CXC-SOB-LOG-NOISE-CALIBRATION], 2026-08-13. Was 64 KiB, calibrated as ~4x
    #: `self/projects` (16,465 B measured). It SHIPPED ALREADY-VIOLATED: on the
    #: authoring commit the deliverable ledger — the payload the spec's own hazard
    #: list names FIRST — was 70,333 bytes on the wire. Five days later that was
    #: 27,009 runaway warnings in 58,589 console lines, 46% of the log: exactly
    #: the storm [CXC-SOB-LOG-NOISE] exists to prevent, produced by the change
    #: that was preventing it.
    #:
    #: 256 KiB clears every enumerated console payload measured (the largest,
    #: `self/deliverables`, is ~110 KB at 178 nodes). But the number is NOT what
    #: makes this safe, and treating it as such is what failed the first time:
    #: `all` is an unbounded projection of a corpus that grew 104 -> 178 nodes in
    #: five days, so any absolute value is a clock, not a fix.
    #:
    #: `_large_payload_warned` is the structural half. One WARNING per namespace
    #: per process makes the absolute value NON-CRITICAL — a re-crossing costs one
    #: line instead of a storm, and that line is a durable audit record: one entry
    #: per oversized namespace, which is precisely the substrate-portability audit
    #: the DEBUG tier was claimed to provide and never did (`grep -c DEBUG` over
    #: 58,589 lines / ~30h of console.log = 0; the tier is not enabled and never
    #: has been).
    #:
    #: A growth-RATE detector was considered and REJECTED. It needs a rate and a
    #: window, both calibrated against payloads its author has in hand — the
    #: identical disease one level up. Prefer the change that removes the failure
    #: mode over the change that makes the detector cleverer.
    LARGE_PAYLOAD_WARN_BYTES = 256 * 1024

    def _topic_for(self, message: BusMessage) -> str:
        """Map a bus message to an MQTT topic."""
        scope = message.scope if message.scope != "auto" else "global"
        return f"{self._topic_prefix}/{scope}/{message.namespace}"

    def _namespace_from_topic(self, topic: str) -> tuple[str, str]:
        """Extract namespace and scope from MQTT topic."""
        parts = topic.split("/", 2)
        if len(parts) == 3:
            return parts[2], parts[1]  # namespace, scope
        return topic, "global"

    def send(self, message: BusMessage):
        """Publish a bus message to MQTT.

        Before the connect callback lands, messages are QUEUED (not dropped)
        and flushed in order on connect.

        BEFORE `start()` TOO ([SPEC:CXC-SOURCES-ON-BUS] [CXC-SOB-PRE-START-HOLD]).
        This branch used to DROP a send with no client, on the premise that it
        meant a configuration error. The injected-bus seam ([CXC-SOB-HANDLE])
        made it the console's normal startup: `runtime.main()` starts the
        in-process sources before `app.run()` starts the bus, and every source
        publishes NOW, then parks, so 20 first values were dropped per start.
        The same bounded queue holds them; a never-started transport is visible
        through the cap, the counted overflow and `health()` (`started: False`,
        `pending: N`), not by discarding data.

        A SEND WHILE THE QUEUE IS NOT EMPTY JOINS THE BACK of it, with the link
        up or down ([CXC-SOB-HQ-R1-ORDER]); only a send that finds the queue
        empty and the link up publishes, and that publish is its first attempt.
        `send()` raises in exactly two cases ([CXC-SOB-IF-SEND-ERROR-MODEL]): a
        permanent failure of that first attempt, and any failure of a `hold`
        False message. A message that is queued is never serialised here.
        """
        to_raise = None
        # `hold` defaults to True: a message from a composebus that predates the
        # field is an ordinary, held message.
        hold = getattr(message, "hold", True)
        with self._pending_lock:
            up = self._link_up()
            if not hold:
                if not up:
                    # THE DO-NOT-HOLD MARK ([BLOCK-TRANSPORT-MQTT]). The
                    # message declared itself worthless once stale; flushed on
                    # reconnect it would be aged from its arrival and read as
                    # new. Dropped, and counted in the same health counter as
                    # a cap overflow. No log line: dropping it is the design,
                    # and it recurs on every tick of an outage.
                    self._pending_dropped += 1
                    self._pending_unheld += 1
                    return
                # With the link up it goes out at once, ahead of the queue: it
                # carries no order promise and is never retained. A failure
                # reaches the caller, is counted and logged, and is not retried.
                try:
                    self._send_now(message)
                except Exception as e:                       # noqa: BLE001
                    self._count_lost_send(message, e)
                    to_raise = e
            elif self._pending or not up:
                first_pre_start = self._client is None and not self._pending
                self._pending.append(message)
                if len(self._pending) > self.PENDING_MAX:
                    self._shed_oldest(message)
                self._ensure_retry()
                if first_pre_start:
                    self._log(
                        logging.INFO,
                        f"MQTT transport not started yet; holding messages "
                        f"until the first connect "
                        f"(first: '{message.namespace}')")
            else:
                # Queue empty, link up: the message is the front, in flight
                # (it counts in `pending` while it is published).
                self._pending.append(message)
                kind, exc = self._attempt_front()
                if kind is _DROPPED_PERMANENT:
                    to_raise = exc
                elif kind is _FAILED:
                    self._ensure_retry()
        if to_raise is not None:
            raise to_raise

    def _link_up(self) -> bool:
        """The one "link up" signal: `health()["connected"]`, the link flag
        AND a network loop not known dead, and a client to send through."""
        return self._client is not None and self.is_connected

    def _log(self, level: int, text: str) -> None:
        """Log a line of this transport after the queue lock is released: at
        once when the calling thread does not hold it."""
        self._pending_lock.log(logger, level, text)

    def _topic_or_namespace(self, message: BusMessage) -> str:
        try:
            return self._topic_for(message)
        except Exception:                                    # noqa: BLE001
            return str(getattr(message, "namespace", "?"))

    def _shed_oldest(self, newest: BusMessage) -> None:
        """The cap: drop the OLDEST queued message that is not in flight,
        counted in `pending_dropped`, with the overflow WARNING (thinned on the
        link's throttle). A shed message's attempt count goes with it."""
        index = 1 if self._inflight else 0
        del self._pending[index]
        if index == 0:
            self._front_attempts = 0
            self._front_warned = False
        self._pending_dropped += 1
        # VISIBLE, not per message: the first drop at the cap is one WARNING,
        # repeats are thinned on the same throttle as connect failures
        # (LinkHealth, SUMMARY_EVERY_S), and the count is in
        # health()["pending_dropped"]. A transport that never connects would
        # otherwise drop silently.
        state = ("not started" if self._client is None
                 else "connected, retrying a failed send" if self._link_up()
                 else "not connected")
        self._link.throttled_log(
            logging.WARNING, "pre-connect queue overflow",
            f"MQTT pre-connect queue is full (cap "
            f"{self.PENDING_MAX}, transport {state}); "
            f"dropping the oldest held message, first: "
            f"'{newest.namespace}'",
            "MQTT pre-connect queue still full, dropping the oldest",
            extra=lambda: (f", {self._pending_dropped} dropped "
                           f"since the last flush"))

    def _count_lost_send(self, message: BusMessage, exc: BaseException) -> None:
        """A message that is gone for a failed send: count it in the counter of
        its class and log ONE WARNING with the topic and the exception class,
        never the exception text or the value ([CXC-SOB-IF-SEND-ERROR-MODEL])."""
        topic = self._topic_or_namespace(message)
        if isinstance(exc, _PERMANENT_ERRORS):
            self._send_dropped_permanent += 1
            self._log(logging.WARNING,
                      f"MQTT dropped a message that can never be sent: "
                      f"'{topic}' ({type(exc).__name__})")
        else:
            self._send_dropped_transient += 1
            self._log(logging.WARNING,
                      f"MQTT dropped a message after a failed send: "
                      f"'{topic}' ({type(exc).__name__})")

    def _pop_front(self) -> None:
        del self._pending[0]
        self._front_attempts = 0
        self._front_warned = False

    def _attempt_front(self):
        """Publish the front message once. Called with the lock held; the
        message stays in `_pending` while it is published.

        -> `(kind, exception)`: `_SENT`; `_DROPPED_PERMANENT` or
        `_DROPPED_TRANSIENT` (removed, counted, logged: the caller goes on to
        the next message); or `_FAILED` (a transient failure that does not
        drop it: it stays at the FRONT and nothing behind it is attempted)."""
        message = self._pending[0]
        self._inflight = True
        try:
            self._send_now(message)
        except Exception as e:                               # noqa: BLE001
            self._inflight = False
            return self._after_failed_attempt(message, e)
        finally:
            self._inflight = False
        self._pop_front()
        return _SENT, None

    def _after_failed_attempt(self, message: BusMessage, exc: Exception):
        topic = self._topic_or_namespace(message)
        name = type(exc).__name__
        if isinstance(exc, _PERMANENT_ERRORS):
            self._pop_front()
            self._count_lost_send(message, exc)
            return _DROPPED_PERMANENT, exc
        # TRANSIENT. Only an attempt that failed with the link up counts.
        if self._link_up():
            self._front_attempts += 1
        attempts = self._front_attempts
        if attempts >= self.FLUSH_RETRY_MAX_ATTEMPTS:
            self._pop_front()
            self._send_dropped_transient += 1
            self._log(logging.WARNING,
                      f"MQTT dropped a message after {attempts} failed "
                      f"send attempt(s): '{topic}' ({name})")
            return _DROPPED_TRANSIENT, exc
        self._next_attempt_at = _monotonic() + self.FLUSH_RETRY_INTERVAL_S
        if not self._front_warned:
            self._front_warned = True
            self._log(logging.WARNING,
                      f"MQTT send of '{topic}' failed ({name}); the message "
                      f"stays at the front of the queue and is retried")
        else:
            self._log(logging.DEBUG,
                      f"MQTT send of '{topic}' failed again ({name}), "
                      f"attempt {attempts}")
        return _FAILED, exc

    def _send_now(self, message: BusMessage):
        topic = self._topic_for(message)
        qos = _QOS_MAP.get(message.type, 0)

        # RETAIN + AGE ([BP-MQTT-QOS]).
        # The expiry is attached ONLY to retained messages: on a non-retained
        # publish it would govern nothing a subscriber can observe, and an
        # `exp` in that envelope would invite a receiver to compute an age from
        # a number that was never counting down.
        retain = RETAIN_BY_TYPE.get(message.type, False)
        # A COMMAND NAMESPACE is stamped retain=False by the bus
        # ([CXC-CBK-COMMAND-NAMESPACE]): neither the broker nor this transport's
        # reassert cache keeps it, so no late joiner and no reconnect replays it.
        # `getattr` with True: a message from a composebus that predates the mark.
        if not getattr(message, "retain", True):
            retain = False
        body = message.to_json()
        props = None
        if retain:
            expiry = self._expiry_for(message)
            body[EXPIRY_KEY] = expiry
            props = _publish_properties(expiry)
        payload = json.dumps(body)

        # DP-CIO-18: verify message size. Two tiers ([CXC-SOB-LOG-NOISE]) — see
        # GUIDELINE_PAYLOAD_BYTES / LARGE_PAYLOAD_WARN_BYTES above.
        size = len(payload)
        if size > self.LARGE_PAYLOAD_WARN_BYTES:
            # ONCE PER NAMESPACE per process ([CXC-SOB-LOG-NOISE-CALIBRATION]).
            # A namespace that is oversized is oversized on EVERY send — it is a
            # standing fact, not an event, and re-reporting a standing fact at
            # the publish rate is how one warning became 46% of the log. The
            # first line carries the fact; the storm carried nothing.
            if message.namespace not in self._large_payload_warned:
                self._large_payload_warned.add(message.namespace)
                self._log(
                    logging.WARNING,
                    f"Message to '{message.namespace}' is {size} bytes "
                    f"(over the {self.LARGE_PAYLOAD_WARN_BYTES}-byte runaway "
                    f"threshold). Reported ONCE per namespace per process; "
                    f"further oversized sends to this namespace are silent."
                )
        elif size > self.GUIDELINE_PAYLOAD_BYTES:
            self._log(
                logging.DEBUG,
                f"Message to '{message.namespace}' is {size} bytes "
                f"(exceeds the {self.GUIDELINE_PAYLOAD_BYTES}-byte DP-CIO-18 "
                f"guideline; fine on MQTT, would need fragmenting on CAN/UART)"
            )

        if retain and message.type is MessageType.STATE:
            # Publish AND record under the one lock the connect's replay takes
            # ([CXC-SOB-RETAINED-REASSERT-ON-RECONNECT]). Without it a connect
            # on the network thread could replay the PREVIOUS value after this
            # send went out and before its cache entry landed, leaving the
            # broker's retained copy stale until the next send. paho's publish
            # queues the packet and does not wait on the network, so holding
            # the lock across it does not stall the network thread. Recorded
            # only AFTER publish returned without raising: a send that failed
            # was never on the wire, so it is not a value to restore.
            with self._pending_lock:
                self._client.publish(topic, payload, qos=qos, retain=retain,
                                     properties=props)
                self._retained_cache[topic] = {
                    "payload": payload, "qos": qos, "expiry": expiry,
                    "sent_at": _monotonic(),
                    "identity": (message.source, message.sequence,
                                 message.timestamp),
                }
            return
        self._client.publish(topic, payload, qos=qos, retain=retain,
                             properties=props)

    def do_not_retain(self, namespace: str) -> None:
        """`namespace` was declared a COMMAND ([CXC-CBK-COMMAND-NAMESPACE]):
        evict what the reconnect re-assert cache holds for it, so a declaration
        made after a first publish also stops the repeat at the next CONNACK.
        Later sends carry `retain = False` and are never cached."""
        with self._pending_lock:
            for topic in [t for t in self._retained_cache
                          if self._namespace_from_topic(t)[0] == namespace]:
                del self._retained_cache[topic]

    def subscribe(self, namespace: str, callback: Callable[[BusMessage], None]):
        """Subscribe to a namespace via MQTT: one broker filter for both its
        global and local topics, subscribed once per connection (a second
        SUBSCRIBE of a filter makes the broker send its retained value again,
        to every subscriber of that filter)."""
        topic = f"{self._topic_prefix}/+/{namespace}"
        with self._pending_lock:            # see `_on_connect_ok`
            self._subscribers[namespace].append(callback)
            self._routes().add(topic, key=namespace)
            self._subscribe_if_up(topic)

    def subscribe_all(self, callback: Callable[[BusMessage], None]):
        """Subscribe to ALL incoming messages (for bus-level dispatch)."""
        self._all_subscribers.append(callback)

    def _pattern_topic(self, pattern: str) -> str:
        """Map a ComposeIO trailing-glob pattern to an MQTT topic filter.

        'jumpdrive/*' -> '{prefix}/+/jumpdrive/#'  (MQTT '#' includes the
        parent level, so this also matches '{prefix}/global/jumpdrive');
        '*'           -> '{prefix}/#'  (every scope, every namespace).
        """
        if pattern == "*":
            return f"{self._topic_prefix}/#"
        prefix = pattern[:-2] if pattern.endswith("/*") else pattern
        return f"{self._topic_prefix}/+/{prefix}/#"

    def subscribe_pattern(self, pattern: str):
        """[CXC-FL-PATTERN]: widen reception via MQTT's native wildcard —
        matching traffic arrives even for namespaces never registered.

        Called once for each bus subscription of `pattern`; the filter is
        subscribed once per connection and never unsubscribed
        (`_SubscriptionRoutes`)."""
        topic = self._pattern_topic(pattern)
        with self._pending_lock:            # see `_on_connect_ok`
            self._pattern_topics.add(topic)
            self._routes().add(topic, key=pattern, wide=True)
            self._subscribe_if_up(topic)

    # ------------------------------------------------------------------ #
    # SUBSCRIPTION IDENTIFIERS — see MQTT5_ADOPTION["subscription_identifiers"]
    # and `_SubscriptionRoutes`. Made at first use, so `__init__` is not
    # touched. `_sub_ids` is what the CONNACK of the current connection said.
    # ------------------------------------------------------------------ #
    _route_table = None
    _sub_ids = False
    _sub_ids_warned = False
    #: copies that carried identifiers of no filter with a subscriber, and were
    #: not the bus's own copy (the copy of `_bus/#`, which serves no subscription,
    #: where an older filter such as '*' owns the topic)
    copies_for_no_subscriber = 0

    def _routes(self) -> _SubscriptionRoutes:
        if self._route_table is None:
            self._route_table = _SubscriptionRoutes()
        return self._route_table

    def _note_connack(self, properties) -> None:
        """Read Subscription Identifiers Available from the CONNACK (absent
        means available, MQTT 5 §3.2.2.3.12). Without them nothing is
        subscribed with an identifier and every copy is delivered as it comes;
        a broker that says 0 is told ONCE in a WARNING. With no v5 property
        bag at all (a 3.1.1 callback, a test double) nothing is said: this
        transport always connects with MQTT 5, whose CONNACK always has one."""
        if properties is None or _subscribe_properties(1) is None:
            self._sub_ids = False
            return
        available = bool(getattr(properties, "SubscriptionIdentifierAvailable", 1))
        self._sub_ids = available
        if not available and not self._sub_ids_warned:
            self._sub_ids_warned = True
            self._log(logging.WARNING,
                      f"MQTT broker {self._broker}:{self._port} offers no subscription "
                      f"identifiers: where this bus's subscriptions overlap (an exact name "
                      f"beside a pattern over it, or '*'), a publish may be delivered once "
                      f"per matching subscription")

    def _subscribe_if_up(self, topic: str) -> None:
        """Subscribe `topic` now if the link is up and it is not yet subscribed
        on this connection; otherwise the next CONNACK subscribes it. The lock
        is held."""
        if self._connected and self._client is not None \
                and topic not in self._routes().live:
            self._subscribe_filter(self._client, topic, self._subscribe_options())

    def _subscribe_filter(self, client, topic: str, options) -> None:
        """One SUBSCRIBE of a composeio/ filter, with its identifier when the
        broker takes them. The lock is held."""
        routes = self._routes()
        props = _subscribe_properties(routes.add(topic)) if self._sub_ids else None
        result = self._sub(client, topic, options, props)
        rc, mid = result if isinstance(result, tuple) and len(result) == 2 else (0, None)
        if rc not in (0, None):
            return
        routes.live.add(topic)
        if mid is not None:
            routes.pending[mid] = topic

    def _on_subscribe(self, client, userdata, mid, reason_codes, properties=None):
        """A SUBACK. A refused filter delivers nothing, so it is said once and
        never made the owner of the bus's own copy (`_SubscriptionRoutes`)."""
        codes = (list(reason_codes) if isinstance(reason_codes, (list, tuple))
                 else [reason_codes])
        with self._pending_lock:
            routes = self._routes()
            topic = routes.pending.pop(mid, None)
            if topic is None or not any(_reason_value(c) >= 0x80 for c in codes):
                return
            routes.refused.add(topic)
            routes.live.discard(topic)
            self._log(logging.WARNING,
                      f"MQTT broker refused the subscription '{topic}' "
                      f"({', '.join(str(c) for c in codes)}): nothing arrives for it")

    # ------------------------------------------------------------------ #
    # FOREIGN CHANNELS — see the block comment on `Transport.send_foreign`.
    # ------------------------------------------------------------------ #
    # On MQTT a foreign channel IS a bare topic (no `composeio/` prefix, no
    # scope segment, no BusMessage envelope) — which is exactly what
    # `compose_projects/intelligence/<id>/{in,out}` and a WLED `<deviceTopic>/api` already are.
    # So this override is thin BY DESIGN: the value it adds is not translation,
    # it is that the CALLER no longer imports paho, no longer builds a client,
    # and no longer runs a second network loop. The framing decision moved from
    # nine modules into this one.
    def send_foreign(self, channel: str, payload, *, qos: int = 1) -> bool:
        self._reject_composeio_channel(channel)
        if not self._connected or self._client is None:
            # Deliberately NOT queued into `_pending`: that queue holds
            # BusMessages and is flushed through `_send_now`, which frames an
            # envelope and derives a `composeio/` topic. A foreign frame has
            # neither. Refusing loudly beats inventing a second queue whose
            # ordering relative to the first is undefined.
            logger.warning(
                "MQTT not connected — foreign frame to %r DROPPED", channel)
            return False
        if isinstance(payload, (bytes, bytearray)):
            body = bytes(payload)
        elif isinstance(payload, str):
            body = payload.encode("utf-8")
        else:
            body = json.dumps(payload).encode("utf-8")
        self._client.publish(channel, body, qos=qos)
        return True

    def subscribe_foreign(self, channel: str, callback) -> bool:
        """Subscribe a bare topic (or topic FILTER — `+`/`#` pass through).

        Dispatch is kept OFF `_on_message`'s bus path on purpose: a foreign
        payload is not a BusMessage and `BusMessage.from_json` would raise on
        every single one, so routing it through that handler would fill the log
        with "Failed to process MQTT message" for traffic that is perfectly
        well-formed for its own protocol.
        """
        self._reject_composeio_channel(channel)
        with self._pending_lock:            # see `_on_connect_ok`
            self._foreign_subs.setdefault(channel, []).append(callback)
        if self._connected and self._client:
            self._client.subscribe(channel, qos=1)
            self._client.message_callback_add(channel, self._on_foreign_message)
            return True
        # Not connected YET is not a refusal: `_on_connect` re-subscribes the
        # whole set, the same contract the namespace and pattern sets have.
        return self._client is not None

    def _on_foreign_message(self, client, userdata, mqtt_msg):
        with self._pending_lock:            # a snapshot: subscribe_foreign may run meanwhile
            subs = [(f, list(cbs)) for f, cbs in self._foreign_subs.items()]
        for filt, callbacks in subs:
            if not _topic_matches(filt, mqtt_msg.topic):
                continue
            for cb in callbacks:
                try:
                    cb(mqtt_msg.topic, mqtt_msg.payload)
                except Exception as e:                       # noqa: BLE001
                    logger.error(f"Foreign subscriber callback error: {e}")

    def unsubscribe(self, namespace: str, callback: Callable[[BusMessage], None]):
        with self._pending_lock:            # see `_on_connect_ok`
            if namespace in self._subscribers:
                try:
                    self._subscribers[namespace].remove(callback)
                except ValueError:
                    pass

    def start(self):
        """Connect to MQTT broker."""
        # A transport that was stopped and is started again retries again.
        with self._pending_lock:
            with self._retry_ctl:
                self._stopped = False
            self._ensure_retry()
        if self._client is not None:
            return  # Already started (guard against double-start from bus + app)

        try:
            import paho.mqtt.client as mqtt
        except ImportError:
            logger.error("paho-mqtt not installed. Run: pip install paho-mqtt")
            return

        # MQTT 5, EXPLICITLY. paho's default is MQTTv311 (protocol 4) and this
        # call passed no `protocol=`, so the stack negotiated 3.1.1 — where
        # PUBLISH properties do not exist, `MessageExpiryInterval` is silently
        # ignored, and a retained message therefore carries NO AGE. The whole
        # age contract above is unavailable at 3.1.1, so the version is not an
        # optimisation here, it is the mechanism.
        #
        # VERIFIED against the live broker (mqtt-broker.local:1883,
        # 2026-08-14) rather than assumed: an MQTT 5 CONNECT returns Success
        # with CONNACK properties [ReceiveMaximum: 20, TopicAliasMaximum: 10],
        # and the broker decrements Message Expiry Interval on retained
        # delivery (sent 120, a subscriber 9 s later received 111).
        #
        # Built through `new_paho_client` so paho 2.x constructs too (it
        # requires a CallbackAPIVersion; see the helper).
        self._client = new_paho_client(mqtt=mqtt, client_id=self._client_id,
                                       protocol=mqtt.MQTTv5)
        if self._username:
            self._client.username_pw_set(self._username, self._password)

        self._set_will()

        self._client.on_connect = self._on_connect
        self._client.on_connect_fail = self._on_connect_fail
        self._client.on_message = self._on_message
        self._client.on_disconnect = self._on_disconnect
        self._client.on_subscribe = self._on_subscribe

        # A host that can never resolve: one loud, recorded error, no loop
        # thread. It cannot become valid without a config change, so retrying
        # would only spin; health() carries the reason meanwhile.
        bad_host = _broker_host_error(self._broker)
        if bad_host is not None:
            self._record_failure(
                bad_host,
                f"MQTT not connecting: {bad_host}. Fix the broker setting and "
                f"restart; this transport stays DOWN until then.")
            return

        try:
            # SESSION SEMANTICS ARE DECLARED, NOT DEFAULTED. paho's v5 default is
            # MQTT_CLEAN_START_FIRST_ONLY, which is a third behaviour ("clean on
            # the first connect, resume afterwards") that nobody here chose. We
            # want neither surprise: clean_start=True with SessionExpiryInterval
            # 0 says a reconnecting subscriber gets the CURRENT world (which
            # retain now delivers) and not a replay of everything it missed. On a
            # flaky RF link the replay is a flood of superseded values, each
            # arriving looking live. See MQTT5_ADOPTION["session_expiry_interval"].
            #
            # ASYNC, SO A FAILED FIRST CONNECT IS RETRIED. This used to be the
            # blocking `connect()` followed by `loop_start()`: when the broker
            # was unreachable at start, `connect()` raised, `loop_start()` never
            # ran, and nothing ever retried. The process stayed up and looked
            # healthy while queueing into a connection that would never come
            # (measured: a ComposeServer container with no MQTT socket for 2+
            # days). `connect_async()` only records the target; paho's loop
            # thread makes the first attempt and every later one with the
            # backoff above, so "down at start" and "dropped mid-run" are now
            # the same case, and `on_connect` re-subscribes + flushes on each.
            # The sequence (backoff, connect_async, supervised loop) is
            # `connect_with_backoff`, shared with `bus_client`.
            connect_with_backoff(self._client, self._broker, self._port,
                                 keepalive=60,
                                 min_delay=self.RECONNECT_MIN_DELAY_S,
                                 max_delay=self.RECONNECT_MAX_DELAY_S,
                                 clean_start=True,
                                 properties=_connect_properties())
        except Exception as e:
            # Only a malformed target reaches here (connect_async does no I/O);
            # an unreachable broker is retried by the loop thread instead.
            self._last_connect_error = str(e)
            logger.error(f"MQTT connection setup failed: {e}")

    def _set_will(self) -> None:
        """Register the v5 Last Will, if one was declared.

        WHY THIS IS THE STRONGEST THING v5 BUYS AFTER MESSAGE EXPIRY. [D4] made
        the per-node heartbeat load-bearing — for a quiet-by-construction
        namespace like `throttle/*` it is the ONLY liveness signal there is — and
        a heartbeat has one structural weakness: a node that dies cannot send the
        beat that says so, so its death is inferred from silence after a timeout.
        A WILL IS PUBLISHED BY THE BROKER. It converts an inference into an
        announcement.

        Will Delay Interval is v5-only, and it is the difference between "this
        node died" and "this node's Wi-Fi blinked": the broker holds the will for
        the delay, and cancels it if the session resumes first.
        """
        if self._will_namespace is None or self._client is None:
            return
        msg = BusMessage(namespace=self._will_namespace,
                         type=MessageType.HEARTBEAT,
                         value=self._will_value,
                         source=self._client_id,
                         scope="global")
        props = _will_properties(self._will_delay_s)
        self._client.will_set(
            self._topic_for(msg), json.dumps(msg.to_json()),
            qos=_QOS_MAP.get(MessageType.HEARTBEAT, 0),
            retain=RETAIN_BY_TYPE.get(MessageType.HEARTBEAT, False),
            properties=props)

    # Resolved at first use and rebound on the instance (so `__init__` is not
    # touched): the options object, and whether it was resolved.
    _sub_opts = None
    _sub_opts_resolved = False

    def _subscribe_options(self):
        """v5 SubscribeOptions (noLocal) for this transport, or None to take the
        default subscription.

        None rather than a default-valued SubscribeOptions on purpose: passing
        an options object changes paho's code path, and a transport that has
        opted into nothing should take the identical path it took yesterday.
        When noLocal is wanted but paho cannot express it, say so ONCE: the
        bus's fingerprint memory is then the only suppressor of this
        transport's own echoes.
        """
        if self._sub_opts_resolved:
            return self._sub_opts
        opts = None
        if self._no_local:
            try:
                from paho.mqtt.subscribeoptions import SubscribeOptions
            except ImportError:
                logger.warning(
                    "MQTT noLocal is unavailable (this paho has no "
                    "SubscribeOptions): the broker will hand this client's own "
                    "publishes back, and the bus's fingerprint fallback "
                    "suppresses them, with its counted limit "
                    "(ComposeIOBus.self_echo_early_evictions).")
            else:
                opts = SubscribeOptions(qos=1, noLocal=True)
        self._sub_opts, self._sub_opts_resolved = opts, True
        return opts

    @property
    def echoes_own_sends(self) -> bool:
        """False when every composeio/ subscription carries noLocal, so the bus
        keeps no self-echo memory for this transport; True otherwise."""
        return self._subscribe_options() is None

    def stop(self):
        """Disconnect from MQTT broker.

        The held-queue retry ends first: it makes no attempt after `stop()`
        returns. A connect flush that is running is NOT ended: what was held
        goes out on the first connect ([CXC-SOB-PRE-START-HOLD]), so `stop()`
        waits for it before it closes the connection.

        Both waits share one limit, STOP_JOIN_TIMEOUT_S, so neither a publish
        that does not return nor a flush that does not end can hang `stop()`.
        It never waits for its own thread: not when a log handler on the retry
        thread calls it, and not when a signal handler calls it on a thread
        that holds the queue lock (see `_stop_retry`).
        """
        deadline = time.monotonic() + self.STOP_JOIN_TIMEOUT_S
        self._stop_retry(deadline)
        # The connect callback holds the queue lock from "connected" to
        # "flushed", so once the lock is free no flush is under way.
        if not self._pending_lock.wait_free(
                max(0.0, deadline - time.monotonic())):
            logger.warning("MQTT flush or send still running "
                           f"{self.STOP_JOIN_TIMEOUT_S}s after stop(); "
                           "closing the connection")
        if self._client:
            # disconnect() behind every pending packet, then join the loop.
            stop_network_loop(self._client)
            self._connected = False

    @property
    def is_connected(self) -> bool:
        """`health()["connected"]`: the link flag AND a network loop that is
        not known dead ([CXC-SOB-NETWORK-LOOP-SURVIVES])."""
        if not self._connected:
            return False
        alive, _ = (network_loop_state(self._client)
                    if self._client is not None else (None, None))
        return alive is not False

    # The link state lives in `self._link` (a `LinkHealth`, shared with
    # bus_client); these keep the names the rest of this class uses.
    @property
    def _connected(self) -> bool:
        return self._link.connected

    @_connected.setter
    def _connected(self, value: bool) -> None:
        self._link.connected = value

    @property
    def _connect_failures(self) -> int:
        return self._link.failures

    @_connect_failures.setter
    def _connect_failures(self, value: int) -> None:
        self._link.failures = value

    @property
    def _last_connect_error(self):
        return self._link.last_error

    @_last_connect_error.setter
    def _last_connect_error(self, value) -> None:
        self._link.last_error = value

    @property
    def _fail_log(self) -> dict:
        return self._link.fail_log

    def health(self) -> dict:
        """The link state behind `is_connected`, for a health check to read.

        `connected` IS `is_connected` (one signal, not a parallel one); the rest
        says why it is false: never started, or how many attempts have failed
        since the last success and with what error.
        """
        alive, crashes = (network_loop_state(self._client)
                          if self._client is not None else (None, None))
        return self._link.health(started=self._client is not None,
                                 pending=len(self._pending),
                                 pending_dropped=self._pending_dropped,
                                 retained_cached=len(self._retained_cache),
                                 retained_replayed=self._retained_replayed,
                                 loop_alive=alive, loop_crashes=crashes,
                                 send_dropped_permanent=self._send_dropped_permanent,
                                 send_dropped_transient=self._send_dropped_transient)

    def _on_connect_fail(self, client, userdata):
        """paho could not open the connection; its loop thread will retry."""
        self._connected = False
        self._record_failure(
            "connection attempt failed",
            f"MQTT connect to {self._broker}:{self._port} failed; retrying "
            f"with backoff {self.RECONNECT_MIN_DELAY_S}-"
            f"{self.RECONNECT_MAX_DELAY_S}s, {len(self._pending)} message(s) "
            f"held",
            level=outage_log_level(self._link, self._client))

    def _record_failure(self, kind: str, first_line: str,
                        level: int = logging.ERROR) -> None:
        """Count one failed attempt, and log it through the throttle."""
        self._link.record_failure(
            kind, first_line,
            f"MQTT connect to {self._broker}:{self._port} still failing ({kind})",
            level=level,
            extra=lambda: f", {len(self._pending)} message(s) held")

    def _throttled_log(self, level: int, kind: str, first_line: str,
                       summary: str) -> None:
        """Log a repeating failure without flooding.

        The first line of each KIND is logged at once. Repeats of that kind
        produce at most one summary line, with the count, per
        FAILURE_LOG_SUMMARY_S. Kinds are tracked separately, so a refused
        login (a CONNACK refusal, then paho's disconnect for the dropped
        socket) is two kinds thinned independently rather than two kinds
        that keep resetting each other.
        """
        self._link.throttled_log(
            level, kind, first_line, summary,
            extra=lambda: f", {len(self._pending)} message(s) held")

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        # `properties` DEFAULTS so both callback arities work: MQTT 5 passes a
        # 5th argument, 3.1.1 does not. A TypeError raised here would happen
        # inside paho's network thread, where it would be swallowed and the
        # transport would simply never mark itself connected — a dead bridge
        # with no error, which is the failure class this whole change is about.
        #
        # `rc == 0` is correct under BOTH protocols: v5 delivers a
        # `ReasonCodes` whose __eq__ compares against an int by value, so
        # Success (0) still tests equal. Verified against paho 1.6.1.
        if rc == 0:
            # Under the pending lock from "connected" to "flushed": a send on
            # another thread either lands in `_pending` before this (and is
            # flushed here, in order) or sees the link up after it (and goes
            # straight out, after everything held). [CXC-SOB-PRE-START-HOLD]
            with self._pending_lock:
                self._note_connack(properties)
                self._on_connect_ok(client)
        else:
            # NAME THE REASON. A refused v5 CONNECT is the GOOD failure mode —
            # paho does not downgrade, so this is a loud stop rather than a
            # connection that quietly drops every property — but it is only good
            # if the log says what to do about it. Thinned like any repeated
            # failure: an auth error retried every 30 s must not log 2,900
            # identical lines a day.
            self._record_failure(
                f"CONNACK refused: {_connack_reason(rc)}",
                f"MQTT connection to {self._broker}:{self._port} REFUSED: "
                f"{_connack_reason(rc)}. This client requires MQTT 5 "
                f"(paho does NOT fall back to 3.1.1).")

    def _on_connect_ok(self, client) -> None:
        """A successful CONNACK: resubscribe and flush. Called with the
        pending lock held (see `_on_connect`).

        The three subscription sets are SNAPSHOTS taken here, under the lock
        their mutators also take (`subscribe`, `subscribe_pattern`,
        `subscribe_foreign`, `unsubscribe`). Iterating the live dicts let a
        source thread's subscribe raise "dictionary changed size during
        iteration" on paho's thread: the flush below never ran, the link stayed
        marked up, and every held message was stranded. A subscribe that lands
        after the snapshot is not lost: it sees the link up and subscribes
        itself. And whatever one re-subscribe raises, the flush still runs:
        each subscription is tried on its own, and the flush is in `finally`.
        """
        failed = self._link.record_success()
        connect_started = _monotonic()
        try:
            if failed:
                self._log(logging.INFO,
                          f"MQTT connected after {failed} failed attempt(s)")
            self._log(logging.INFO,
                      f"MQTT connected to {self._broker}:{self._port} "
                      f"(MQTT 5)")
            opts = self._subscribe_options()
            foreign = list(self._foreign_subs)
            # Re-subscribe every composeio/ filter (each exact namespace, each
            # wildcard pattern [CXC-FL-PATTERN], and the infrastructure topics),
            # oldest identifier first, so the broker confirms them in the order
            # `_SubscriptionRoutes` takes the bus's own copy from.
            for topic, what in self._filters_for_new_connection():
                self._resub(lambda t=topic: self._subscribe_filter(client, t, opts), what)
            # Re-subscribe FOREIGN channels (peer protocols on this substrate).
            # NoLocal is NOT applied here even when enabled: a foreign channel is
            # another protocol's topic, and suppressing our own echo on it would
            # silently change a peer protocol's semantics from inside our
            # transport. Our loopback problem is on `composeio/` topics.
            for filt in foreign:
                def _foreign(f=filt):
                    client.subscribe(f, qos=1)
                    client.message_callback_add(f, self._on_foreign_message)
                self._resub(_foreign, filt)
        finally:
            # Order is re-subscribe, flush, replay ([CXC-SOB-RETAINED-REASSERT-
            # ON-RECONNECT]): a topic sent by the flush is newer than any cached
            # copy and must go out once, so the replay runs after it and skips
            # whatever was sent from `connect_started` on.
            #
            # Nothing raises out of the connect callback, and the replay runs
            # whatever the flush did ([CXC-SOB-HQ-R5-UNCHANGED] (e)).
            try:
                self._flush_pending()
            except Exception as e:                           # noqa: BLE001
                self._log(logging.ERROR,
                          f"MQTT flush on connect failed: {type(e).__name__}")
            try:
                self._replay_retained(connect_started)
            except Exception as e:                           # noqa: BLE001
                self._log(logging.ERROR,
                          f"MQTT retained replay failed: {type(e).__name__}")
            self._ensure_retry()

    def _filters_for_new_connection(self) -> list:
        """(filter, what a failure names) for every composeio/ filter of this
        transport, each given its identifier, oldest first, for a new
        connection. The lock is held."""
        routes = self._routes()
        routes.new_connection()
        named = {f"{self._topic_prefix}/+/{ns}": ns for ns in list(self._subscribers)}
        named.update({topic: topic for topic in list(self._pattern_topics)})
        named[f"{self._topic_prefix}/+/_bus/#"] = "_bus/#"
        for topic, what in named.items():
            routes.add(topic, key=what if what in self._subscribers else None,
                       wide=what not in self._subscribers)
        return sorted(named.items(), key=lambda item: routes.ids[item[0]])

    def _replay_retained(self, connect_started: float) -> int:
        """Re-publish each cached retained STATE value, byte for byte, with its
        REMAINING expiry. Called with `_pending_lock` held, from the connect.

        The payload string is the one first sent: `seq`, `ts`, `src`, `val` and
        `exp` are the original's, nothing is rebuilt and no sequence number is
        drawn, so an old value is not presented as freshly made. The Message
        Expiry Interval is what is LEFT of the original, so a receiver's
        `age = exp - remaining` keeps counting from the original send.
        Renewing a copy's
        life is the live source's job, not this one's.
        """
        now = _monotonic()
        replayed = skipped_flushed = skipped_expired = skipped_queued = 0
        # A topic that still has a message in the queue is skipped: the cached
        # value is older than the queued one ([CXC-SOB-HQ-R1B-REPLAY]). The
        # skip ends when that message is published or dropped; a dropped one
        # was never sent and leaves the cache entry as it was.
        queued = {self._topic_or_namespace(m) for m in self._pending}
        for topic, entry in list(self._retained_cache.items()):
            if entry["sent_at"] >= connect_started:
                skipped_flushed += 1
                continue
            if topic in queued:
                skipped_queued += 1
                continue
            remaining = entry["expiry"] - int(now - entry["sent_at"])
            if remaining < 1:
                skipped_expired += 1
                continue
            try:
                self._client.publish(
                    topic, entry["payload"], qos=entry["qos"], retain=True,
                    properties=_publish_properties(remaining))
                replayed += 1
            except Exception as e:                           # noqa: BLE001
                self._log(logging.ERROR,
                          f"MQTT retained replay of '{topic}' failed: "
                          f"{type(e).__name__}: {e}")
        self._retained_replayed = replayed
        self._log(
            logging.INFO,
            f"MQTT retained replay: {replayed} topic(s) replayed, "
            f"{skipped_flushed + skipped_expired + skipped_queued} skipped "
            f"({skipped_flushed} sent by this connect's flush, "
            f"{skipped_expired} expired, {skipped_queued} still queued)")
        return replayed

    def _forget_if_superseded(self, topic: str, payload: dict, mqtt_msg) -> None:
        """A LIVE message on a cached topic from a different writer means a
        newer value exists: drop the cache entry so a replay cannot overwrite it
        ([DD-SOB-RETAINED-REPLAY-SCOPE]). Our own echo has the same identity and
        keeps the entry; a retained delivery (re-subscribe) never invalidates."""
        if topic is None or getattr(mqtt_msg, "retain", False):
            return
        identity = (payload.get("src", ""), payload.get("seq", 0),
                    payload.get("ts"))
        with self._pending_lock:
            entry = self._retained_cache.get(topic)
            if entry is not None and entry["identity"] != identity:
                del self._retained_cache[topic]

    def _resub(self, do, what: str) -> None:
        """One re-subscribe on connect; a failure is logged, never fatal to
        the rest of the connect (the other subscriptions and the flush)."""
        try:
            do()
        except Exception as e:                               # noqa: BLE001
            self._log(logging.ERROR,
                      f"MQTT re-subscribe of '{what}' on connect failed: "
                      f"{type(e).__name__}: {e}")

    @staticmethod
    def _sub(client, topic: str, options, properties=None):
        """Subscribe, passing v5 SubscribeOptions and SUBSCRIBE properties (a
        subscription identifier) only when we have some. -> paho's (rc, mid)."""
        extra = {} if properties is None else {"properties": properties}
        if options is None:
            return client.subscribe(topic, qos=1, **extra)
        return client.subscribe(topic, options=options, **extra)

    def _flush_pending(self) -> int:
        """Publish everything held, in order, from the front. -> how many went
        out.

        A flush attempts the front message at once, whatever the retry
        interval ([CXC-SOB-HQ-R2-RETRY]). A message that can never be sent is
        dropped, counted and logged, and the flush goes on to the next at
        once; any other failure keeps the message at the FRONT and ends the
        flush, and the retry thread (or the next connect) tries it again. The
        queue is never swapped out: a message stays in `_pending` while it is
        published, so a send that arrives meanwhile joins the back."""
        with self._pending_lock:
            if not self._pending:
                unheld, self._pending_unheld = self._pending_unheld, 0
                if unheld:
                    self._pending_dropped = 0
                    self._log(logging.INFO,
                              f"MQTT reconnected; {unheld} do-not-hold "
                              f"message(s) were dropped while disconnected")
                return 0
            return self._drain()

    def _drain(self, retry: bool = False) -> int:
        """Attempt the front message until the queue is empty or a transient
        failure keeps one at the front. The lock is held. -> messages sent.
        After `stop()` the RETRY attempts no further message: the rest stays
        queued and pending. A connect flush finishes what it started, and
        `stop()` waits for it."""
        sent = 0
        while self._pending:
            if retry and self._stopped:
                return sent
            kind, _ = self._attempt_front()
            if kind is _SENT:
                sent += 1
            elif kind is _FAILED:
                return sent
        # The queue is empty: report the drops counted since the last report.
        unheld, self._pending_unheld = self._pending_unheld, 0
        dropped, self._pending_dropped = self._pending_dropped, 0
        if sent or dropped:
            overflow = dropped - unheld
            unheld_note = (f"; {unheld} do-not-hold message(s) dropped while "
                           f"disconnected" if unheld else "")
            if overflow:
                self._log(
                    logging.WARNING,
                    f"MQTT flushed {sent} pre-connect message(s); "
                    f"{overflow} older one(s) were dropped "
                    f"(queue cap {self.PENDING_MAX}){unheld_note}")
            else:
                self._log(logging.INFO,
                          f"MQTT flushed {sent} pre-connect "
                          f"message(s){unheld_note}")
        return sent

    # ------------------------------------------------------------------
    # The retry ([CXC-SOB-HQ-R2-RETRY]). A thread of its own, never paho's.
    # ------------------------------------------------------------------
    def _ensure_retry(self) -> None:
        """Start the retry thread if there is something to retry: the link is
        up, the queue is not empty, nothing is running and `stop()` has not
        been called. The lock is held. The thread ends when the queue is empty
        or the link is down, so an idle transport has no thread.

        Nothing is raised. The stop flag, the registration and the start are
        one step under `_retry_ctl`, so a `stop()` on another thread never sees
        a thread that has not started, and none starts after it set its flag.
        (A `stop()` from a signal handler on THIS thread can land inside the
        step: the thread may then still start, and ends without an attempt.)
        If the thread cannot start, nothing records a retry as running: one
        WARNING is logged and the next send or connect tries again.
        `_retry_ctl` is taken with the queue lock held, never the other way
        round."""
        if (self._stopped or not self._pending
                or self._retry_active is not None or not self._link_up()):
            return
        stop_event = threading.Event()
        thread = threading.Thread(target=self._retry_main, args=(stop_event,),
                                  name="mqtt-held-retry", daemon=True)
        failed = None
        with self._retry_ctl:
            if self._stopped:
                return
            self._retry_threads[thread] = stop_event
            try:
                thread.start()
            except Exception as e:                           # noqa: BLE001
                self._retry_threads.pop(thread, None)
                failed = e
            else:
                self._retry_active = thread
        if failed is not None:
            self._log(logging.WARNING,
                      f"MQTT held-queue retry could not start "
                      f"({type(failed).__name__}); will try again on the "
                      f"next send or connect")

    def _retry_main(self, stop_event: threading.Event) -> None:
        """Try the front message again `FLUSH_RETRY_INTERVAL_S` after its last
        failed attempt, until the queue is empty, the link is down (the next
        connect flushes) or `stop()` is called. Each pass takes the queue lock
        and releases it before waiting, and its log lines are written after
        the release."""
        from composeio.source_bus import guarded_tick       # late: source_bus imports this module's package
        me = threading.current_thread()
        st = {"wait": None, "done": False}

        def _pass() -> None:
            # A failed pass waits one retry interval before the next, so a fault that repeats is
            # a slow retry and not a spin. A pass that completes sets its own wait.
            st["wait"] = self.FLUSH_RETRY_INTERVAL_S
            with self._pending_lock:
                if (stop_event.is_set() or self._stopped
                        or not self._pending or not self._link_up()):
                    if self._retry_active is me:
                        self._retry_active = None
                    st["done"] = True
                    return
                now = _monotonic()
                if now >= self._next_attempt_at:
                    st["wait"] = None
                    self._drain(retry=True)
                else:
                    st["wait"] = self._next_attempt_at - now

        # The retry publishes to the bus, so each pass runs through the ONE guard
        # ([CXC-SOB-TICK-SURVIVES]): one Exception is logged (thinned) and the next pass runs.
        # This transport has no bus of its own to say "failing" on, so the log is the signal.
        tick = guarded_tick(_pass, name="mqtt-held-retry")
        try:
            while True:
                tick()
                if st["done"]:
                    return
                if st["wait"] is not None:
                    stop_event.wait(st["wait"])
        finally:
            with self._pending_lock:
                if self._retry_active is me:
                    self._retry_active = None
            with self._retry_ctl:
                self._retry_threads.pop(me, None)

    def _stop_retry(self, deadline: float) -> None:
        """End the retry: no attempt after this returns, no thread left.

        A caller that holds the queue lock is a signal handler (or a publish)
        on a thread inside `send()`, `start()` or the connect. It joins
        nothing: the retry thread may not have started yet, and it needs that
        lock to end. It cannot be publishing, since a publish holds the lock.
        Its event and `_stopped` are set, so it ends without an attempt as
        soon as the interrupted call releases the lock."""
        with self._retry_ctl:
            self._stopped = True
            running = list(self._retry_threads.items())
        for _, stop_event in running:
            stop_event.set()
        if self._pending_lock.held_by_me():
            return
        me = threading.current_thread()
        for thread, _ in running:
            if thread is not me:
                thread.join(max(0.0, deadline - time.monotonic()))
                if thread.is_alive():
                    logger.warning("MQTT held-queue retry did not end within "
                                   f"{self.STOP_JOIN_TIMEOUT_S}s of stop()")

    def _on_disconnect(self, client, userdata, rc, properties=None):
        self._connected = False
        if rc != 0:
            # Thinned by rc: against a broker that refuses the login, paho calls
            # this after EVERY refused CONNACK, which unthinned was one WARNING
            # per attempt (about 2,880 a day at the 30 s cap). A drop after a
            # good connection still logs at once, because a successful CONNACK
            # clears the throttle.
            self._throttled_log(
                logging.WARNING, f"disconnect rc={rc}",
                f"MQTT unexpected disconnect (rc={rc}), will auto-reconnect",
                f"MQTT disconnects (rc={rc}) repeating")

    @staticmethod
    def _annotate_age(msg: BusMessage, payload: dict, mqtt_msg) -> None:
        """Stamp how this message ARRIVED: retained or live, and how old.

        THE PROBLEM THIS SOLVES. A retained message carries no age. The broker
        hands a late subscriber the last value with no indication whether it is
        one second or three days old, and a receiver's age counter starts at
        RECEIPT — so a stale retained value looks perfectly fresh at exactly
        the moment a subscriber is least able to detect it. That is the precise
        lie the freshness contract was ratified
        to prevent, and retain implemented without this would re-create it.

        THE MECHANISM. MQTT 5's Message Expiry Interval is decremented BY THE
        BROKER, so `age = published - remaining` is measured in broker-relative
        elapsed time and requires NO CLOCK AGREEMENT between publisher and
        subscriber. That matters because D4 rejected per-message timestamps on
        exactly that ground: `_bus/time` is one-way at one-second resolution
        and CH32V003 parts run on internal oscillators at +/-1% (~36 s/hour),
        so the clock-offset error would exceed the staleness being measured.
        Verified live against mqtt-broker.local: published 120, delivered
        111 to a subscriber 9 s later.

        UNKNOWN IS NOT ZERO. If either number is missing — an older publisher,
        a 3.1.1 peer, a foreign tool's retained value — the age is genuinely
        unknowable and is reported as None. Defaulting to 0.0 there would
        present an undatable value as brand new, which is the whole failure
        being engineered out. A live (non-retained) message is age 0.0 because
        it was just published, and that IS known.
        """
        msg.retained = bool(getattr(mqtt_msg, "retain", False))
        if not msg.retained:
            msg.age_s = 0.0
            return
        published = payload.get(EXPIRY_KEY)
        props = getattr(mqtt_msg, "properties", None)
        remaining = getattr(props, "MessageExpiryInterval", None)
        if published is None or remaining is None:
            msg.age_s = None            # UNKNOWN — deliberately not 0.0
            return
        # `max(0.0, ...)`: a broker returning more than was sent (clock skew, a
        # republished copy) must not yield a NEGATIVE age, which would read as
        # "from the future" and defeat any threshold comparison downstream.
        msg.age_s = max(0.0, float(published) - float(remaining))

    def _on_message(self, client, userdata, mqtt_msg):
        """Handle incoming MQTT message — deserialize and dispatch to subscribers.

        ONE COPY PER FILTER ([MQTT5_ADOPTION] "subscription_identifiers"). A
        copy that carries subscription identifiers goes to the subscribers of
        the filters it was sent for, each at most once, and is the bus's own
        copy only for the oldest live filter of its topic
        (`_SubscriptionRoutes`). A copy for no filter with a subscriber, that is
        not the bus's own, is counted and goes nowhere. A copy without
        identifiers (a broker that offers none) goes to everyone, as it comes.
        Equal bytes never suppress anything."""
        try:
            payload = json.loads(mqtt_msg.payload.decode())
            route = self._route_copy(mqtt_msg)
            if route is not None and not route[0] and not route[1]:
                self.copies_for_no_subscriber += 1
                return
            msg = self._message_from(payload, mqtt_msg)
            if msg is None:
                return
            self._annotate_age(msg, payload, mqtt_msg)
            self._forget_if_superseded(getattr(mqtt_msg, "topic", None), payload,
                                       mqtt_msg)
            self._dispatch_copy(msg, route)
        except Exception as e:
            logger.error(f"Failed to process MQTT message: {e}")

    def _route_copy(self, mqtt_msg) -> "tuple | None":
        """(the bus subscriptions a copy is for, whether it is the bus's own
        copy), or None when it carries no identifiers to route by."""
        ids = _subscription_ids(mqtt_msg) if self._sub_ids else []
        if not ids:
            return None
        topic = mqtt_msg.topic
        exact = f"{self._topic_prefix}/+/{self._namespace_from_topic(topic)[0]}"
        with self._pending_lock:
            return self._routes().route(topic, exact, ids)

    def _message_from(self, payload: dict, mqtt_msg) -> "BusMessage | None":
        """The BusMessage of an arrived envelope, or None for one the kernel
        refused (counted in `malformed`)."""
        try:
            msg = BusMessage.from_json(payload)
        except UnknownMessageTypeName:
            raise
        except ValueError as e:
            # The kernel refused the envelope's gw, ttl_ms or present_at:
            # drop it, deliver nothing, count it
            # ([REQ-TRANSPORT-MALFORMED-ENVELOPE]).
            self.malformed += 1
            logger.warning(
                f"Malformed envelope on {getattr(mqtt_msg, 'topic', '?')} "
                f"dropped (malformed={self.malformed}): {e}")
            return None
        # The link does not declare clock_shared True, so present_at is
        # removed here, before the bus sees it ([REQ-LINK-DECLARATION-
        # CLOCK-SHARED], [REQ-LINK-DECLARATION-CLOCK-SHARED]).
        msg, degraded = apply_link_time_relation(msg, self.profile.link)
        if degraded:
            self.present_at_degraded += 1
        return msg

    def _dispatch_copy(self, msg: BusMessage, route) -> None:
        """Hand one copy to the namespace subscribers of its exact filter and to
        the bus (`subscribe_all`), which reads `delivered_for` and `for_bus`."""
        keys = None if route is None else route[0]
        if keys is None or msg.namespace in keys:
            for cb in self._subscribers.get(msg.namespace, []):
                try:
                    cb(msg)
                except Exception as e:
                    logger.error(f"Subscriber callback error: {e}")
        if route is not None:
            msg.delivered_for, msg.for_bus = route
        # Dispatch to wildcard subscribers (bus-level dispatch)
        for cb in self._all_subscribers:
            try:
                cb(msg)
            except Exception as e:
                logger.error(f"All-subscriber callback error: {e}")
