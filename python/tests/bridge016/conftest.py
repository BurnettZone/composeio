"""Shared test data for the gateway-identity acceptance tests.

CMP-GATEWAY-IDENTITY (composebus 0.1.6 bridge).

The NS-, ROUTE- and LINK- fixtures are plain data with the values the spec
states. A value the spec leaves unknown is None (or absent from the dict), never
a guess. Nothing here imports a 0.1.6 name: the tests import those inside their
own bodies, so a missing 0.1.6 name fails one test, not the whole module.
"""

from __future__ import annotations

import os

os.environ["COMPOSEIO_OVERLAY_ENV"] = "none"

import itertools
import sys
import types
import uuid

import pytest


# --------------------------------------------------------------------------- #
# NS- fixtures: the namespaces the scenarios name, with the attributes the view
# gives them. `tier` is the view's word; `expiry_s` and `event_max_age_s` are
# the view's values where it gives one.
# --------------------------------------------------------------------------- #

#: The names the scenarios publish on, as the view writes them.
NAMES = types.SimpleNamespace(
    boat1_throttle_x="boat1/throttle/x",
    cmd_go="cmd/go",
    ev_ping="ev/ping",
    fx_5460="fx/5460",
    fx_882="fx/882",
    throttle_left="throttle/left",
    throttle_left_setpoint="throttle/left/setpoint",
    throttle_right="throttle/right",
    throttle_x="throttle/x",
    x="x",
)

#: The 16-bit hash both fx/882 and fx/5460 carry (inference I-14 in the view).
FX_SHARED_HASH = 0xD6CB

NAMESPACES = {
    "NS-BOAT1-THROTTLE-X": {"name": NAMES.boat1_throttle_x, "scope": "auto",
                            "type": "state", "tier": "live-control"},
    "NS-CMD-GO": {"name": NAMES.cmd_go, "scope": "auto", "type": "command",
                  "tier": "telemetry", "expiry_s": 1, "retain": False},
    "NS-EV-PING": {"name": NAMES.ev_ping, "scope": "auto", "type": "event",
                   "tier": "telemetry", "event_max_age_s": 30},
    "NS-FX-5460": {"name": NAMES.fx_5460, "scope": "global", "type": "state",
                   "tier": "telemetry", "hash": FX_SHARED_HASH},
    "NS-FX-882": {"name": NAMES.fx_882, "scope": "global", "type": "state",
                  "tier": "telemetry", "hash": FX_SHARED_HASH},
    "NS-THROTTLE-LEFT": {"name": NAMES.throttle_left, "scope": "global",
                         "type": "state", "tier": "live-control"},
    "NS-THROTTLE-LEFT-SETPOINT": {"name": NAMES.throttle_left_setpoint,
                                  "scope": "global", "type": "command",
                                  "tier": "live-control", "expiry_s": 0.5},
    "NS-THROTTLE-RIGHT": {"name": NAMES.throttle_right, "scope": "global",
                          "type": "state", "tier": "live-control"},
    "NS-THROTTLE-X": {"name": NAMES.throttle_x, "scope": "auto",
                      "type": "state", "tier": "live-control"},
    "NS-X": {"name": NAMES.x, "scope": "auto", "type": "state",
             "tier": "telemetry", "retain": False},
}


# --------------------------------------------------------------------------- #
# LINK- fixtures, as LinkDeclaration keyword arguments. An absent key is an
# unknown value (None). `carries_gw` for LINK-CAN-CLASSIC is stated by
# REQ-LINK-DECLARATION-CARRIES-GW, which the view cites for that link.
# --------------------------------------------------------------------------- #

LINK_BY_NAME = {
    "LINK-CAN-CLASSIC": {
        "max_payload_bytes": 8,
        "retains_state": False,
        "carries_identity": True,
        "carries_source": False,
        "carries_seq": False,
        "carries_present_at": False,
        "carries_gw": False,
        "carried_kinds": frozenset({"state", "event", "command", "ack"}),
    },
    "LINK-IN-PROCESS": {
        "max_payload_bytes": sys.maxsize,
        "retains_state": True,
        "carries_identity": True,
        "carries_source": True,
        "carries_seq": True,
        "carries_gw": True,
        "rate_limited": False,
        "carried_kinds": frozenset({"state", "event", "command", "log", "ack"}),
    },
    "LINK-MQTT": {
        "max_payload_bytes": 268435455,
        "retains_state": True,
        "rate_limited": False,
    },
    "LINK-PEER-JSON": {
        "max_payload_bytes": 65536,
        "max_send_msgs_per_s": 1000,
        "max_receive_msgs_per_s": 1000,
        "retains_state": True,
        "carries_identity": True,
        "carries_source": True,
        "carries_seq": True,
        "carries_present_at": True,
        "carries_gw": True,
        "ordered": True,
        "lossy": True,
        "replays_after_outage": frozenset({"event"}),
        "max_hold_s": 60,
        "carried_kinds": frozenset({"state", "event", "command", "ack"}),
    },
    # LINK-UART: every value unknown in the view.
    "LINK-UART": {},
    "LINK-TEST-LOSSY": {
        "carries_identity": True,
        "carries_source": True,
        "carries_seq": True,
        "lossy": True,
    },
    "LINK-TEST-ONE-PER-SECOND": {
        "max_payload_bytes": sys.maxsize,
        "max_send_msgs_per_s": 1,
        "carries_identity": True,
        "carries_source": True,
        "carries_seq": True,
        "carried_kinds": frozenset({"state", "event", "command", "log", "ack"}),
    },
    "LINK-TEST-SLOW": {
        "max_payload_bytes": sys.maxsize,
        "max_send_msgs_per_s": 10,
        "carries_identity": True,
        "carries_source": True,
        "carries_seq": True,
        "carried_kinds": frozenset({"state", "event", "command", "log", "ack"}),
    },
}


# --------------------------------------------------------------------------- #
# ROUTE- fixtures: the route forms the scenarios name, as plain data.
# --------------------------------------------------------------------------- #

ROUTE_BY_NAME = {
    "ROUTE-GW-THROTTLE-LEFT-STATE": {
        "bridge": "gw-a", "from": "throttle/left", "to": "throttle/left",
        "kinds": frozenset({"state"}),
    },
    "ROUTE-GW-THROTTLE-PREFIX-STATE": {
        "bridge": "gw-b", "from": "throttle/*", "to": "throttle/*",
        "kinds": frozenset({"state"}),
    },
    "ROUTE-GW-THROTTLE-SETPOINT-COMMAND": {
        "bridge": "gw-a", "from": "throttle/left/setpoint",
        "to": "throttle/left/setpoint", "kinds": frozenset({"command"}),
    },
}


# --------------------------------------------------------------------------- #
# Fixture functions.
# --------------------------------------------------------------------------- #

_channel_counter = itertools.count(1)


@pytest.fixture
def can_channel() -> str:
    """A loopback CAN channel no other test shares.

    The loopback registry is process-wide, keyed by channel name, so every test
    that needs its own segment takes a fresh name.
    """
    return f"lane-c-gw-{uuid.uuid4().hex[:10]}-{next(_channel_counter)}"


@pytest.fixture
def link_for():
    """Return a function that builds the LinkDeclaration of a LINK- fixture."""

    def _build(name: str):
        from composebus.transport_contract import LinkDeclaration
        return LinkDeclaration(**LINK_BY_NAME[name])

    return _build


@pytest.fixture
def ns():
    """The NS- names (NAMES), so a test reads `ns.throttle_left`."""
    return NAMES


@pytest.fixture
def routes():
    """The ROUTE- fixtures (ROUTE_BY_NAME), as plain dicts."""
    return ROUTE_BY_NAME
