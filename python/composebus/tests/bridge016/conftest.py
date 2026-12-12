"""Fixtures for the composebus 0.1.6 kernel acceptance tests (CMP-COMPOSEBUS-KERNEL).

The NS- fixtures are plain test data, with the values the specs give them
([SPEC:BUS-BRIDGE] and [SPEC:BUS-GATEWAY-IDENTITY]). The
ROUTE- and LINK- fixtures are not in this file: no kernel scenario names one.

One conflict in the specs is recorded here: NS-EV-PING says
``event-max-age-s: 30``, but SCEN-NAMESPACE-EVENT-MAX-AGE-SET-AT-REGISTRATION
registers ``ev/ping`` with no age and expects 60, the default. The scenario's
then-clause is the one tested.
"""

import os

os.environ["COMPOSEIO_OVERLAY_ENV"] = "none"

import pytest

from composebus.bus import ComposeIOBus


@pytest.fixture
def ns():
    """The NS- fixtures, keyed by their spec id."""
    return {
        "NS-BOAT1-THROTTLE-X": {
            "name": "boat1/throttle/x", "scope": "auto", "type": "state",
            "tier": "live-control",
        },
        "NS-CMD-GO": {
            "name": "cmd/go", "scope": "auto", "type": "command",
            "tier": "telemetry", "expiry_s": 1, "retain": False,
        },
        "NS-EV-PING": {
            "name": "ev/ping", "scope": "auto", "type": "event",
            "tier": "telemetry", "event_max_age_s": 30,
        },
        "NS-FX-5460": {
            "name": "fx/5460", "scope": "global", "type": "state",
            "tier": "telemetry",
        },
        "NS-FX-882": {
            "name": "fx/882", "scope": "global", "type": "state",
            "tier": "telemetry",
        },
        "NS-THROTTLE-LEFT": {
            "name": "throttle/left", "scope": "global", "type": "state",
            "tier": "live-control",
        },
        "NS-THROTTLE-LEFT-SETPOINT": {
            "name": "throttle/left/setpoint", "scope": "global",
            "type": "command", "tier": "live-control", "expiry_s": 0.5,
        },
        "NS-THROTTLE-RIGHT": {
            "name": "throttle/right", "scope": "global", "type": "state",
            "tier": "live-control",
        },
        "NS-THROTTLE-X": {
            "name": "throttle/x", "scope": "auto", "type": "state",
            "tier": "live-control",
        },
        "NS-X": {
            "name": "x", "scope": "auto", "type": "state", "tier": "telemetry",
            "retain": False,
        },
    }


@pytest.fixture
def make_bus():
    """Build composebus buses for one test and stop them afterwards.

    Tests start a bus with ``start(announce_time=False)``, so no ``_bus/time``
    clock thread runs.
    """
    made = []

    def _make(bus_id="k", **kwargs):
        bus = ComposeIOBus(bus_id=bus_id, **kwargs)
        made.append(bus)
        return bus

    yield _make
    for bus in made:
        try:
            bus.stop()
        except Exception:  # teardown only: a bus that never started
            pass
