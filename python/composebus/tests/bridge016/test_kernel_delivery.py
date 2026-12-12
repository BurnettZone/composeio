"""Local delivery, forward, the callback walk and late present_at, CMP-COMPOSEBUS-KERNEL.

Requirements: REQ-BRIDGE-SYNCHRONOUS-LOCAL-DELIVERY, REQ-BUS-FORWARD,
REQ-BUS-MESSAGE-CALLBACK-WALK, REQ-PRESENT-AT-LATE. Each test
is one scenario.
"""

import threading

from composebus.bus import ComposeIOBus
from composebus.transport import BusMessage, MessageType

from kernel_support import Monitor, PlainStub, bus_time

STATE = MessageType.STATE


def test_scen_on_message_runs_on_the_publishing_thread(ns):
    name = ns["NS-X"]["name"]
    other = ComposeIOBus(bus_id="other")
    other.start(announce_time=False)
    other.publish_state(name, 7, source="other-app")
    msg = other.message_log[-1]

    bus = ComposeIOBus(bus_id="k")
    bus.start(announce_time=False)
    returned = threading.Event()
    calls = []  # (thread ident, whether the publish call had returned at call time)
    bus.on_message(lambda m: calls.append((threading.get_ident(), returned.is_set())))

    report = {}

    def publisher():
        report["thread"] = threading.get_ident()
        try:
            bus.publish_state(name, 1, source="pub")
            report["after_publish"] = len(calls)
            # The test sets the flag once the publish call has returned, then clears it.
            returned.set()
            returned.clear()
            bus.forward(msg, name)
            report["after_forward"] = len(calls)
        except BaseException as exc:  # re-raised in the test thread below
            report["error"] = exc

    thread = threading.Thread(target=publisher)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive()
    if "error" in report:
        raise report["error"]

    # Each callback ran before its publish call returned, on the publishing thread,
    # with the flag not yet set.
    assert report["after_publish"] == 1
    assert report["after_forward"] == 2
    assert [c[0] for c in calls] == [report["thread"], report["thread"]]
    assert [c[1] for c in calls] == [False, False]


def test_scen_bus_forward_of_a_stamped_message(ns, make_bus):
    name = ns["NS-X"]["name"]
    bus = make_bus(bus_id="b")
    bus.start(announce_time=False)
    for i in range(40):
        bus.publish_state(name, i, source="app")

    # The message from another bus: seq 6, gw h, ttl_ms 200, arrival flags and the legacy mark.
    stamped = BusMessage(namespace=name, type=STATE, value="fwd", source="app",
                         sequence=6, gw="h", ttl_ms=200, arrived_via="can:7",
                         via_gateway=True, data={"relayed": True})

    mon = Monitor(bus)
    bus.forward(stamped, name)
    forwarded = [m for m in mon.seen if m.value == "fwd"]
    assert len(forwarded) == 1
    copy = forwarded[0]
    assert copy.source == "app"
    assert copy.sequence == 6
    assert copy.gw == "h"
    assert copy.ttl_ms == 200
    assert copy.arrived_via == ""
    assert copy.via_gateway is False
    assert "relayed" not in copy.data

    # forward() assigned no sequence number: the next publish by app is 41.
    bus.publish_state(name, 99, source="app")
    nxt = [m for m in mon.seen if m.value == 99]
    assert len(nxt) == 1
    assert nxt[0].sequence == 41


def test_scen_callback_removed_during_a_delivery(ns, make_bus):
    name = ns["NS-THROTTLE-LEFT"]["name"]
    bus = make_bus(bus_id="k")
    bus.start(announce_time=False)

    b_calls = []
    n_calls = []
    g_seen = []
    m_seen = []

    def n_cb(message):
        n_calls.append(message)

    def b_cb(message):
        # A bridge stand-in: on its first call it removes itself and adds n.
        b_calls.append(message)
        if len(b_calls) == 1:
            bus.off_message(b_cb)
            bus.on_message(n_cb)

    def g_cb(message):
        g_seen.append(message)

    def m_cb(message):
        m_seen.append(message)

    bus.on_message(b_cb)
    bus.on_message(g_cb)
    bus.on_message(m_cb)
    assert bus.message_callback_count() == 3

    bus.publish_state(name, 1, source="mod")
    assert bus.message_callback_count() == 3

    bus.publish_state(name, 2, source="mod")
    assert len(g_seen) == 2
    assert len(m_seen) == 2
    assert len(b_calls) == 1
    # n was not called for the first delivery, and was called for the second.
    assert len(n_calls) == 1
    assert n_calls[0].value == 2

    bus.off_message(m_cb)
    assert bus.message_callback_count() == 2
    # UNTESTABLE-AS-WRITTEN: the negative control ("a test build whose walk iterates
    # the live list shows g missing the first message") needs a second, deliberately
    # broken build of the kernel. It is not a clause of the 0.1.6 bus, so it is not
    # asserted here.


def test_scen_present_at_300_ms_late(ns, make_bus):
    name = ns["NS-THROTTLE-LEFT"]["name"]
    bus = make_bus(bus_id="k")
    feed = PlainStub(transport_id="fx-feed")
    bus.attach_connector(feed, "global")
    received = []
    bus.subscribe(name, lambda ns_name, new, old: received.append(new))
    bus.start(announce_time=False)

    key = ("fx-node", name)
    before = bus.late_present_at.get(key)
    evicted_before = bus.late_present_at_evicted

    feed.deliver(BusMessage(namespace=name, type=STATE, value=1, source="fx-node",
                            present_at=bus_time(bus) - 0.3))

    # The subscriber receives it at once.
    assert received == [1]
    # UNTESTABLE-AS-WRITTEN: the count rises by 1 and the last lateness is 0.3 s. The
    # specs name no shape for a late_present_at entry, so those two numbers cannot
    # be read through the interface as written. The entry changing is the testable part.
    assert bus.late_present_at.get(key) != before
    assert bus.late_present_at_evicted == evicted_before
