"""The self-echo FALLBACK must not be outrun, and must say when it is ([CXC-PS-NO-SELF-ECHO]).

THE DEFECT THIS ENCODES.  A bus that publishes a namespace it also imports
(the same-name export + import of `ComposeApp`) ended a burst of N distinct
values on a STALE value over a real MQTT broker.  The bus remembered only the
last 512 envelopes it had emitted; a burst of 1100 pushed the first 588 out
before the broker's echoes of them came back, each of those echoes was then
dispatched as a fresh peer message, and the last one delivered was an OLD value
after the bus's own newest (final state 587, not 1099).  For STATE a duplicate
is not benign: it is an old value written over a new one.

WHERE THE REAL FIX IS.  The MQTT transport now subscribes with the MQTT 5
`noLocal` option, so the broker never returns a client's own publishes
(`test_mqtt_no_local_real.py`).  A memory of what was sent always has an edge
(a cap, a late echo), so the stable fix removes the echo, not the memory.

WHAT THIS FILE COVERS.  The memory that remains is the FALLBACK for a transport
that still echoes (it declares `echoes_own_sends`, the default).  It is bounded
by AGE (`SELF_ECHO_WINDOW_S`) with a hard cap (`SELF_ECHO_MEMORY`).  Its two
edges are documented, and the second is never silent:
  * an echo later than the window is not recognised (it fails open, and for a
    state it can regress the value);
  * the cap evicting a record still younger than the window is COUNTED in
    `ComposeIOBus.self_echo_early_evictions` and LOGGED, once a minute.

`LaggingEchoTransport` models the measured broker: it accepts every send at
once and hands the echoes back only afterwards.
"""
from __future__ import annotations

import logging

from composeio.bus import ComposeIOBus
from composeio.namespace import Scope
from composeio.transport import BusMessage, Transport

BURST = 2000   # more than the old count bound (512) by a wide margin


class LaggingEchoTransport(Transport):
    def __init__(self):
        self.held: list[BusMessage] = []
        self._all: list = []
        self._running = False

    def send(self, message):
        self.held.append(BusMessage.from_json(message.to_json()))

    def release(self):
        held, self.held = self.held, []
        for m in held:
            for cb in list(self._all):
                cb(m)

    def subscribe(self, namespace, callback): pass
    def unsubscribe(self, namespace, callback): pass
    def subscribe_all(self, callback): self._all.append(callback)
    def subscribe_pattern(self, pattern): pass
    def start(self): self._running = True
    def stop(self): self._running = False

    @property
    def is_connected(self): return self._running


class NoEchoTransport(LaggingEchoTransport):
    """A transport that guarantees it never hands a bus's own sends back."""
    echoes_own_sends = False
    kind = "noecho"  # composebus 0.1.6 REQ-TRANSPORT-ID: a transport_id is unique per bus.


def _bus(transport_cls=LaggingEchoTransport):
    t = transport_cls()
    bus = ComposeIOBus(bus_id="burst", global_transport=t)
    bus.start(announce_time=False)
    bus.ensure_namespace("burst/x", scope=Scope.GLOBAL)
    return bus, t


def _eviction_warnings(caplog):
    return [r for r in caplog.records
            if "self_echo_early_evictions" in r.getMessage()]


# --------------------------------------------------------------------------- #
# The burst: the original defect, through the fallback
# --------------------------------------------------------------------------- #

def test_echoes_of_a_burst_are_all_suppressed_and_the_newest_state_stands():
    bus, t = _bus()
    seen = []
    bus.on_message(lambda m: seen.append(m.value))
    for i in range(BURST):
        bus.publish_state("burst/x", i, source="test")
    assert len(seen) == BURST
    t.release()   # the broker's echoes arrive after the whole burst
    assert len(seen) == BURST, (
        f"{len(seen) - BURST} echoes of this bus's own burst were re-dispatched")
    assert bus.get_state("burst/x") == BURST - 1


# --------------------------------------------------------------------------- #
# The window: its VALUE is pinned, so a 1 s window cannot pass
# --------------------------------------------------------------------------- #

def test_the_window_is_at_least_30_seconds():
    assert ComposeIOBus.SELF_ECHO_WINDOW_S >= 30.0


def _late_echo(jump_s):
    """publish 'old', let `jump_s` pass, publish 'new', THEN the echoes arrive."""
    clock = [1000.0]
    bus, t = _bus()
    bus._echo_clock = lambda: clock[0]
    bus.publish_state("burst/x", "old", source="test")
    clock[0] += jump_s
    bus.publish_state("burst/x", "new", source="test")
    seen = []
    bus.on_message(lambda m: seen.append(m.value))
    t.release()
    return bus, seen


def test_an_echo_29_seconds_late_is_still_recognised():
    # a literal 29, not derived from the constant: a window shortened to 1 s or
    # 10 s fails here.
    bus, seen = _late_echo(29.0)
    assert seen == []
    assert bus.get_state("burst/x") == "new"


def test_an_echo_past_the_window_fails_open_and_state_may_regress():
    """The documented limit of the fallback (and the reason noLocal is the fix):
    an echo later than the window is not recognised, and for a state it is an
    old value delivered after the new one."""
    bus, seen = _late_echo(31.0)
    assert seen == ["old"]
    assert bus.get_state("burst/x") == "old"


# --------------------------------------------------------------------------- #
# The cap: a young record evicted is COUNTED and LOGGED, never silent
# --------------------------------------------------------------------------- #

def test_the_cap_bounds_memory_and_counts_the_young_records_it_evicts(caplog):
    clock = [1000.0]
    bus, _ = _bus()
    bus._echo_clock = lambda: clock[0]
    cap, extra = bus.SELF_ECHO_MEMORY, 7
    with caplog.at_level(logging.WARNING, logger="composeio.bus"):
        for i in range(cap + extra):
            bus.publish_state("burst/x", i, source="test")
    assert len(bus._emitted_fingerprints) <= cap
    assert bus.self_echo_early_evictions == extra
    assert len(_eviction_warnings(caplog)) == 1


def test_the_eviction_log_is_once_a_minute_not_once_a_record(caplog):
    clock = [1000.0]
    bus, _ = _bus()
    bus._echo_clock = lambda: clock[0]
    cap = bus.SELF_ECHO_MEMORY
    with caplog.at_level(logging.WARNING, logger="composeio.bus"):
        for i in range(cap + 3):
            bus.publish_state("burst/x", i, source="test")
        for i in range(50):                  # same minute: counted, not logged
            bus.publish_state("burst/x", i, source="test")
        assert bus.self_echo_early_evictions == 53
        assert len(_eviction_warnings(caplog)) == 1
        clock[0] += 61.0                     # a minute on: the records have aged out
        for i in range(cap + 3):             # and a new burst overruns the cap again
            bus.publish_state("burst/x", i, source="test")
    assert bus.self_echo_early_evictions == 56
    assert len(_eviction_warnings(caplog)) == 2


def test_the_eviction_warning_says_what_may_go_wrong(caplog):
    bus, _ = _bus()
    with caplog.at_level(logging.WARNING, logger="composeio.bus"):
        for i in range(bus.SELF_ECHO_MEMORY + 1):
            bus.publish_state("burst/x", i, source="test")
    msg = _eviction_warnings(caplog)[0].getMessage()
    assert "regress" in msg and "noLocal" in msg


def test_a_transport_that_never_echoes_keeps_no_memory_and_raises_no_alarm(caplog):
    """Over MQTT with noLocal a burst past the cap is harmless: nothing is
    echoed, so nothing is remembered and nothing is evicted."""
    bus, _ = _bus(NoEchoTransport)
    with caplog.at_level(logging.WARNING, logger="composeio.bus"):
        for i in range(bus.SELF_ECHO_MEMORY + 10):
            bus.publish_state("burst/x", i, source="test")
    assert len(bus._emitted_fingerprints) == 0
    assert bus.self_echo_early_evictions == 0
    assert _eviction_warnings(caplog) == []


def test_one_noecho_global_connector_does_not_hide_an_echoing_remote_one():
    """`_external_may_echo` is True when ANY external connector may echo, remote
    connectors included.  A bus with a no-echo global transport and a remote
    transport that echoes keeps its memory, so the remote echo of a burst is
    still suppressed and the newest state stands."""
    bus = ComposeIOBus(bus_id="burst", global_transport=NoEchoTransport(),
                       remote_transport=LaggingEchoTransport())
    bus.start(announce_time=False)
    bus.ensure_namespace("burst/r", scope=Scope.REMOTE)
    remote = bus.remote_connector if hasattr(bus, "remote_connector") else bus._remote_connectors[0]
    seen = []
    bus.on_message(lambda m: seen.append(m.value))
    for i in range(20):
        bus.publish_state("burst/r", i, source="test")
    assert len(seen) == 20
    remote.release()   # the remote broker's echoes arrive after the burst
    assert len(seen) == 20, f"{len(seen) - 20} remote echoes were re-dispatched"
    assert bus.get_state("burst/r") == 19
