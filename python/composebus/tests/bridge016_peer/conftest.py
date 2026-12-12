"""Fixtures for the CMP-PEER-TRANSPORT acceptance tests (composebus 0.1.6, lane B).

The NS- and LINK- fixtures are plain test data with the values the lane-B view gives them. A
value the view leaves open is absent from the dict, never guessed. The view names no ROUTE-
fixture for this lane.

The guard's warn-once and publish-once memory is per process run (REQ-PEER-GUARD-REFUSAL-
RECORD, REQ-PEER-GUARD-FAULT-EVENT). Each test is a new run, so the provenance module is
reloaded before each test, which resets that memory. A missing module leaves the reload out and
the test that imports it fails.
"""

import importlib
import os

os.environ["COMPOSEIO_OVERLAY_ENV"] = "none"  # no test reads a developer's live host overlay

import pytest

from composebus.bus import ComposeIOBus
from peer_support import Lab


@pytest.fixture(autouse=True)
def _fresh_guard_process_memory():
    try:
        import composebus.peer.provenance as provenance
    except ImportError:
        yield
        return
    importlib.reload(provenance)
    yield


@pytest.fixture
def ns():
    """The NS- fixtures this lane's scenarios name, keyed by their view id."""
    return {
        "NS-JUMPDRIVE-PRINT": {
            "name": "jumpdrive/print", "scope": "auto", "type": "command",
            "tier": "telemetry", "expiry_s": 30,
        },
        "NS-JUMPDRIVE-S1": {
            "name": "jumpdrive/s1", "scope": "auto", "type": "state",
            "tier": "telemetry",
        },
        "NS-JUMPDRIVE-ALERT": {
            "name": "jumpdrive/alert", "scope": "auto", "type": "event",
            "tier": "telemetry", "event_max_age_s": 2,
        },
        "NS-BUS-FAULT": {
            "name": "_bus/fault", "scope": "auto", "type": "event",
            "tier": "telemetry",
        },
        "NS-BUS-TIME": {
            "name": "_bus/time", "scope": "global", "type": "state",
            "tier": "telemetry", "refresh_period_s": 1, "retain": False,
        },
        "NS-THROTTLE-LEFT": {
            "name": "throttle/left", "scope": "global", "type": "state",
            "tier": "live-control",
        },
    }


@pytest.fixture
def link_peer_json():
    """LINK-PEER-JSON: the declaration the view states for the peer transport. `None` is unknown."""
    return {
        "max_payload_bytes": 65536,
        "max_send_msgs_per_s": 1000,
        "max_receive_msgs_per_s": 1000,
        "ordered": True,
        "lossy": True,
        "retains_state": True,
        "typical_latency_ms": None,
        "carries_identity": True,
        "carries_source": True,
        "carries_seq": True,
        "carries_present_at": True,
        "clock_shared": None,
        "replays_after_outage": frozenset({"event"}),
        "carried_kinds": frozenset({"state", "event", "command", "ack"}),
        "max_hold_s": 60,
    }


@pytest.fixture
def make_bus():
    """Build composebus buses for one test and stop them afterwards. A test attaches its
    connectors and then starts the bus with start(announce_time=False), so no clock thread runs."""
    made = []

    def _make(bus_id="bus"):
        bus = ComposeIOBus(bus_id=bus_id)
        made.append(bus)
        return bus

    yield _make
    for bus in made:
        try:
            bus.stop()
        except Exception:  # teardown only: a bus that never started
            pass


@pytest.fixture
def lab():
    made = Lab()
    yield made
    made.close()
