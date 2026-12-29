"""The limits and wire codes of the bus client contract (spec 109, CFG-BCC-LIMITS and CFG-BCC-WIRE-CODES).

Each constant exists once, here, under the row name of its table, and a test compares each to the
table (REQ-BCC-CONSTANTS-FROM-TABLE). Python carries the rows a behaviour in its scope uses: not the
ten control rows (the control spec's) and not L-FULL-ANNOUNCE (REQ-BCC-ANNOUNCE-STATES is C++ only).
The code below reads the values from these two mappings, never from a second literal.
"""
from __future__ import annotations

#: CFG-BCC-LIMITS, in the unit of the table's own column.
LIMITS = {
    "L-CLIENT-ID-MAX": 31,
    "L-NAME-MAX": 95,
    "L-EVT-TAG-MAX": 23,
    "L-JSON-DEPTH": 8,
    "L-PUBLISH-MIN": 256,
    "L-RECEIVE-MIN": 512,
    "L-SUBS-MIN": 24,
    "L-KEEPALIVE": 30,
    "L-BACKOFF-MIN": 1,
    "L-BACKOFF-MAX": 30,
    "L-HELD-MAX": 64,
    "L-STOP-FLUSH": 10,
    "L-DEFAULT-PORT": 1883,
    "L-HEARTBEAT-INTERVAL": 5,
    "L-LIVENESS-MULT": 3,
    "L-STALENESS-FLOOR": 0.1,
    "L-HEALTH-PERIOD": 60,
    "L-RETAINED-EXPIRY-DEFAULT": 86400,
    "L-REFUSAL-LOG": 10,
    "L-LIVENESS-FIRST-MULT": 6,
}

#: The largest interval, in seconds, that a client accepts: its expiry (L-LIVENESS-MULT times it)
#: still fits MQTT 5's 4-byte Message Expiry Interval, and every wait it bounds fits a timer. It
#: bounds a declared interval, a beat's `interval_s` and a suspension. Not a row of CFG-BCC-LIMITS
#: yet: the spec's next text round adds it there.
INTERVAL_MAX_S = (2 ** 32 - 1) // LIMITS["L-LIVENESS-MULT"]

#: CFG-BCC-WIRE-CODES. A link kind's code is its own row name; the reserved row is 10 to 15.
WIRE_CODES = {
    "CT-STATE": 0, "CT-EVENT": 1, "CT-CONFIG-PUSH": 2, "CT-CONFIG-REQUEST": 3, "CT-HEARTBEAT": 4,
    "CT-DISCOVERY": 5, "CT-TIME-SYNC": 6, "CT-BINDING": 7, "CT-ACK": 8, "CT-LOG-ENTRY": 9,
    "CT-RESERVED": (10, 11, 12, 13, 14, 15),
    "CS-LOCAL": 0, "CS-GLOBAL": 1, "CS-REMOTE": 2, "CS-AUTO": 3,
    "CV-UNKNOWN": 0xFD, "CV-INT32": 0xFE, "CV-FLOAT32": 0xFF,
    "CK-STATE": "CK-STATE", "CK-EVENT": "CK-EVENT", "CK-COMMAND": "CK-COMMAND", "CK-LOG": "CK-LOG",
    "CK-ACK": "CK-ACK",
}

#: The type names a subscriber is handed (REQ-BCC-RECEIVE-TYPES).
DELIVERED_TYPES = ("state", "event", "heartbeat")

#: Every other allocated type name of spec 01 section 1.6 (config_req is spec 01's other spelling).
OWNED_TYPES = ("config_push", "config_request", "config_req", "discovery", "time_sync", "binding",
               "ack", "log_entry")

SCOPES = ("local", "global", "remote", "auto")

#: The suffixes of the internal verdict states (NS-NS-FRESH, NS-NS-VERDICT, NS-NS-CAUSE).
VERDICT_SUFFIXES = ("/_fresh", "/_verdict", "/_cause")

#: The kinds a LINK- node may list in `carried-kinds`.
LINK_KINDS = ("CK-STATE", "CK-EVENT", "CK-COMMAND", "CK-LOG", "CK-ACK")

#: The counters of IF-BCC-COUNTERS. The last six are moved by the control spec and spec 111 only.
#: `recv_duplicate` (a copy the de-duplication withholds) is the build's, ruled for the table's
#: next text.
COUNTER_NAMES = (
    "sent", "send_refused_name", "send_refused_size", "send_refused_nonfinite", "send_refused_type",
    "send_dropped_down", "held_shed", "connects", "connect_failures", "received", "recv_dropped_size",
    "recv_dropped_malformed", "recv_dropped_no_val", "recv_dropped_unknown_type", "events_dropped",
    "coalesced", "subscribe_refused", "recv_duplicate", "retained_command_dropped",
    "config_fetch_failed", "actuation_refused", "command_ignored", "control_refused",
    "membrane_refused",
)

#: Gnomon's publishers of `source=` (x-publishers-of-source of REQ-BCC-SRC-MIGRATION). They are
#: listed, not changed: changing them is Gnomon's (another repository).
SOURCE_PUBLISHERS = tuple(
    [f"gnomon/team_room/room_bus.py:{n}" for n in (747, 756, 773, 778, 854, 981, 1114, 1131)]
    + ["gnomon/team_room/browser_link.py:135"]
    + [f"gnomon/appshost/plugin_operator.py:{n}" for n in (368, 389)])
