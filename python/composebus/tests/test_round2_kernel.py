"""composebus 0.1.6, kernel tests for the arrival wiring, bus time, seq counters and publish ordinal (not locked).

[REQ-BUS-ARRIVAL-STAMP] (enforced): a connector attached to a bus that has already
started is wired by the kernel itself, arrival stamp included.
[REQ-PRESENT-AT-LATE]: `bus_time()` is the host's wall clock, kept monotone; a
`_bus/time` tick does not move it (no tick-plus-elapsed estimate). [REQ-SEQ-FIELD-AT-BRIDGE]: `seq_counter_pairs`, the number of (source, namespace) seq
counters, which are never evicted.
[REQ-SEQ-FIELD-AT-BRIDGE]: `BusMessage.publish_ordinal`, one bus-wide order of local publishes, local
and never serialised.

Each test has a negative control, so a kernel that cannot do the thing fails it.
"""

from composebus.bus import ComposeIOBus
from composebus.transport import BusMessage, MessageType, Transport

NAME = "throttle/left"


class Stub(Transport):
    kind = "stub"

    def __init__(self, transport_id=None):
        super().__init__(transport_id=transport_id)
        self.sent = []
        self.started = False
        self._subscribers = []

    def send(self, message):
        self.sent.append(message)

    def subscribe(self, namespace, callback):
        pass

    def subscribe_all(self, callback):
        self._subscribers.append(callback)

    def unsubscribe(self, namespace, callback):
        pass

    def start(self):
        self.started = True

    def stop(self):
        self.started = False

    @property
    def is_connected(self):
        return self.started

    def deliver(self, message):
        for cb in list(self._subscribers):
            cb(message)


def _seen(bus):
    seen = []
    bus.on_message(lambda m: seen.append(m) if m.namespace == NAME else None)
    return seen


# --- arrival wiring ------------------------------------------------------------------- #

def test_k5_a_connector_attached_to_a_started_bus_is_wired_and_stamped():
    bus = ComposeIOBus(bus_id="k5")
    bus.start(announce_time=False)
    try:
        late = Stub(transport_id="late")
        bus.attach_connector(late, "global")      # after start; nobody else wires it
        seen = _seen(bus)
        late.deliver(BusMessage(namespace=NAME, type=MessageType.STATE, value=1,
                                source="far-node"))
        assert [m.arrived_via for m in seen] == ["late"]
        assert bus.get_state(NAME) == 1
    finally:
        bus.stop()


def test_k5_negative_control_a_connector_attached_to_a_bus_never_started_is_not_wired():
    """Wiring at attach is for a STARTED bus only (0.1.5's moment otherwise is
    start()): before start, the stub has no subscriber, so nothing arrives."""
    bus = ComposeIOBus(bus_id="k5n")
    early = Stub(transport_id="early")
    bus.attach_connector(early, "global")
    assert early._subscribers == []
    bus.start(announce_time=False)
    try:
        assert len(early._subscribers) == 1
    finally:
        bus.stop()


def test_k5_wiring_is_idempotent_one_delivery_per_message():
    """A caller that wires again (0.1.5's app.py did) adds no second dispatch."""
    bus = ComposeIOBus(bus_id="k5i")
    bus.start(announce_time=False)
    try:
        late = Stub(transport_id="late")
        bus.attach_connector(late, "global")
        bus._wire_transport_incoming(late)
        bus._wire_transport_incoming(late)
        assert len(late._subscribers) == 1
        seen = _seen(bus)
        late.deliver(BusMessage(namespace=NAME, type=MessageType.STATE, value=2))
        assert len(seen) == 1
    finally:
        bus.stop()


def test_k5_a_slot_assignment_on_a_started_bus_is_wired_too():
    """The `_global` setter (ComposeApp's path) goes through the same commit."""
    bus = ComposeIOBus(bus_id="k5s")
    bus.start(announce_time=False)
    try:
        late = Stub(transport_id="slot")
        bus._global = late
        seen = _seen(bus)
        late.deliver(BusMessage(namespace=NAME, type=MessageType.STATE, value=3))
        assert [m.arrived_via for m in seen] == ["slot"]
    finally:
        bus.stop()


# --- bus time ------------------------------------------------------------------- #

class _Clocks:
    def __init__(self):
        self.wall = 1_000_000.75
        self.mono = 50.0


def _clocked_bus(monkeypatch, bus_id):
    c = _Clocks()
    bus = ComposeIOBus(bus_id=bus_id)
    monkeypatch.setattr(bus, "_wall_clock", lambda: c.wall)
    monkeypatch.setattr(bus, "_monotonic", lambda: c.mono)
    return bus, c


def test_k1_bus_time_is_the_wall_clock(monkeypatch):
    bus, c = _clocked_bus(monkeypatch, "k1a")
    assert bus.bus_time() == c.wall
    c.wall += 0.25
    assert bus.bus_time() == c.wall


def test_k1_a_received_tick_does_not_move_bus_time(monkeypatch):
    """Negative control of the withdrawn estimate: a master's tick that
    disagrees with this host's wall clock changes nothing."""
    bus, c = _clocked_bus(monkeypatch, "k1b")
    feed = Stub(transport_id="feed")
    bus.attach_connector(feed, "global")
    bus.start(announce_time=False)
    try:
        feed.deliver(BusMessage(namespace="_bus/time", type=MessageType.TIME_SYNC,
                                value=2_000_000, source="master"))
        assert bus.bus_time() == c.wall
        bus.send_message(BusMessage(namespace="_bus/time", type=MessageType.TIME_SYNC,
                                    value=3_000_000, source="k1b", scope="global"))
        assert bus.bus_time() == c.wall
    finally:
        bus.stop()


def test_k1_bus_time_never_decreases_when_the_wall_clock_is_set_back(monkeypatch):
    """[REQ-PRESENT-AT-LATE]: it returns the larger of the wall clock and its last value."""
    bus, c = _clocked_bus(monkeypatch, "k1c")
    first = bus.bus_time()
    c.wall -= 5.0
    assert bus.bus_time() == first, "bus time went backwards with the wall clock"
    c.wall = first + 0.5
    assert bus.bus_time() == first + 0.5


# --- P1 ------------------------------------------------------------------- #

def test_p1_seq_counter_pairs_counts_the_counters_and_none_is_evicted():
    bus = ComposeIOBus(bus_id="p1")
    base = bus.seq_counter_pairs
    assert isinstance(base, int)
    for i in range(5000):
        bus._next_seq("s", f"n/{i}")
    assert bus.seq_counter_pairs == base + 5000
    bus._next_seq("s", "n/0")                      # an existing pair adds none
    assert bus.seq_counter_pairs == base + 5000
    # not evicted: the first pair still counts on from where it was
    assert bus._next_seq("s", "n/0") == 3


# --- publish ordinal ------------------------------------------------------------------- #

def test_k6_every_local_publish_takes_the_next_bus_wide_ordinal():
    bus = ComposeIOBus(bus_id="k6")
    bus.start(announce_time=False)
    try:
        seen = []
        bus.on_message(lambda m: seen.append(m) if m.namespace.startswith("o/") else None)
        bus.publish_state("o/a", 1, source="A")
        bus.publish_state("o/b", 1, source="B")
        bus.publish_event("o/a", "ping", source="A")
        bus.forward(BusMessage(namespace="far/x", type=MessageType.STATE, value=1,
                               source="C", sequence=7), "o/c")
        ordinals = [m.publish_ordinal for m in seen]
        assert None not in ordinals
        assert ordinals == sorted(ordinals) and len(set(ordinals)) == 4
        # seq is per (source, namespace): A and B both start at 1 and cannot
        # order the two; the ordinal does.
        assert [m.sequence for m in seen[:2]] == [1, 1]
    finally:
        bus.stop()


def test_k6_the_ordinal_is_never_serialised_and_is_cleared_on_arrival():
    sender = ComposeIOBus(bus_id="k6s")
    receiver = ComposeIOBus(bus_id="k6r")
    feed = Stub(transport_id="feed")
    receiver.attach_connector(feed, "global")
    receiver.start(announce_time=False)
    try:
        out = []
        sender.on_message(lambda m: out.append(m) if m.namespace == NAME else None)
        sender.publish_state(NAME, 5, source="A")
        msg = out[0]
        assert msg.publish_ordinal is not None
        d = msg.to_json()
        assert "publish_ordinal" not in d
        d["publish_ordinal"] = 12345
        assert BusMessage.from_json(d).publish_ordinal is None
        seen = _seen(receiver)
        feed.deliver(msg)              # the object itself, as an in-process link would
        assert seen[0].publish_ordinal is None
        assert msg.publish_ordinal is not None   # the sender's object is not written
    finally:
        receiver.stop()
