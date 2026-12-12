"""Acceptance tests, CMP-GATEWAY-IDENTITY: the CAN gateway rules.

Covers REQ-CAN-GATEWAY-ID-RANGE, REQ-CAN-GATEWAY-OWN-ID-HEARD,
REQ-CAN-HASH-COLLISION-SEND and -SUBSCRIBE, REQ-CAN-NODE-ID-ZERO,
REQ-CAN-OVERSIZE-STATE, REQ-CAN-PREFIX-ON-NARROW-LINK,
REQ-CAN-RELAYED-SEND-FROM-GATEWAY-ID, REQ-CAN-TRANSPORT-DECLARATION,
REQ-CAN-FRAME-PRIORITY-TIER, REQ-CAN-EVENT-COUNTER, REQ-PRESENT-AT-CAN and
REQ-RELAYED-DETERMINATION as the CAN transport meets it. Scenario ids are quoted
in each docstring.
"""

from __future__ import annotations

import inspect
import re
import threading
import time

import pytest

from composebus.bus import ComposeIOBus
from composebus.transport import BusMessage, MessageType
from composeio.transport_can import (
    CANTransport,
    arbitration_priority,
    can_id_ns_hash,
    decode_arbitration_id,
    loopback_bus,
)

#: The 16-bit hash both fx/882 and fx/5460 carry (NS-FX-882, inference I-14).
FX_SHARED_HASH = 0xD6CB


def _sent(channel: str) -> list:
    """Every (arb_id, data) frame that went onto a loopback segment."""
    return list(loopback_bus(channel).sent)


def _state_from_node(channel: str, node_id: int, namespace: str, value=1):
    """A second CAN node puts one STATE on the segment, with src `node_id`."""
    sender = CANTransport(channel=channel, backend="loopback", node_id=node_id)
    sender.send(BusMessage(namespace=namespace, type=MessageType.STATE,
                           value=value, scope="global"))
    return sender


# --------------------------------------------------------------------------- #
# REQ-CAN-EVENT-COUNTER
# --------------------------------------------------------------------------- #

def test_scen_can_counter_window(ns):
    """SCEN-CAN-COUNTER-WINDOW.

    Counter steps on two CAN names, through composeio.transport_can.CanCounterCheck
    ([REQ-CAN-EVENT-COUNTER]): observe(name, counter) returns (verdict, missing). The first name
    reads 3, 4, 6, 14, 15, 0, 12; the second reads 10, then 3.
    """
    from composeio.transport_can import CanCounterCheck

    check = CanCounterCheck()
    first_name = ns.throttle_left_setpoint
    second_name = ns.throttle_left

    verdicts = [check.observe(first_name, counter)
                for counter in (3, 4, 6, 14, 15, 0, 12)]
    assert verdicts == [
        ("first", 0),
        ("ok", 0),
        ("gap", 1),
        ("gap", 7),
        ("ok", 0),
        ("ok", 0),
        ("reordered", 0),
    ]

    assert check.observe(second_name, 10) == ("first", 0)
    assert check.observe(second_name, 3) == ("restart", 0)


# --------------------------------------------------------------------------- #
# REQ-CAN-FRAME-PRIORITY-TIER
# --------------------------------------------------------------------------- #

def test_scen_can_frames_on_two_buses_with_different_tiers(ns, can_channel):
    """SCEN-CAN-FRAMES-ON-TWO-BUSES-WITH-DIFFERENT-TIERS.

    Two buses in one process, each with a CANTransport on its own loopback
    segment. b1 gives boat1/throttle/x PRIORITY_LIVE_CONTROL and b2 PRIORITY_BULK.
    A third CANTransport on a third segment is attached to no bus. Each bus
    publishes a STATE on the name, and the third transport is handed one. The
    frame bits are read from each segment.
    """
    from composebus.transport import (
        DEFAULT_PRIORITY,
        PRIORITY_BULK,
        PRIORITY_LIVE_CONTROL,
        namespace_hash,
        priority_for,
        priority_for_namespace,
    )

    name = ns.boat1_throttle_x
    ch1 = can_channel
    ch2 = f"{can_channel}-2"
    ch3 = f"{can_channel}-3"

    b1 = ComposeIOBus(bus_id="gw-tier-1")
    b2 = ComposeIOBus(bus_id="gw-tier-2")
    t1 = CANTransport(channel=ch1, backend="loopback")
    t2 = CANTransport(channel=ch2, backend="loopback")
    b1.attach_connector(t1, "global")
    b2.attach_connector(t2, "global")
    t3 = CANTransport(channel=ch3, backend="loopback")

    assert b1.register_namespace_priority(name, PRIORITY_LIVE_CONTROL) == PRIORITY_LIVE_CONTROL
    assert b2.register_namespace_priority(name, PRIORITY_BULK) == PRIORITY_BULK

    b1.send_message(BusMessage(namespace=name, type=MessageType.STATE, value=1,
                               source="gw-tier-1", scope="global"))
    b2.send_message(BusMessage(namespace=name, type=MessageType.STATE, value=1,
                               source="gw-tier-2", scope="global"))
    t3.send(BusMessage(namespace=name, type=MessageType.STATE, value=1,
                       scope="global"))

    h = namespace_hash(name)

    def _tiers(channel):
        return {arbitration_priority(arb) for arb, _ in _sent(channel)
                if can_id_ns_hash(arb) == h}

    assert _tiers(ch1) == {PRIORITY_LIVE_CONTROL}
    assert _tiers(ch2) == {PRIORITY_BULK}
    assert _tiers(ch3) == {DEFAULT_PRIORITY}
    # The module functions are unchanged by the per-bus tables.
    assert priority_for_namespace(name) == DEFAULT_PRIORITY
    assert priority_for(name, MessageType.STATE) == DEFAULT_PRIORITY


# --------------------------------------------------------------------------- #
# REQ-CAN-GATEWAY-ID-RANGE
# --------------------------------------------------------------------------- #

def test_scen_gateway_id_inside_range():
    """SCEN-GATEWAY-ID-INSIDE-RANGE.

    A gateway transport on the socketcan backend with node_id 12:
    require_gateway_node_id returns without raising.
    """
    from composebus.transport_contract import require_gateway_node_id

    gw = CANTransport(channel="can0", backend="socketcan", node_id=12, gateway=True)
    assert require_gateway_node_id(gw.node_id, gw.backend, gw.gateway) is None


def test_scen_gateway_id_outside_range():
    """SCEN-GATEWAY-ID-OUTSIDE-RANGE.

    A gateway transport on the socketcan backend with node_id 5:
    require_gateway_node_id raises ValueError and its message names 12 to 15.
    """
    from composebus.transport_contract import require_gateway_node_id

    gw = CANTransport(channel="can0", backend="socketcan", node_id=5, gateway=True)
    with pytest.raises(ValueError) as info:
        require_gateway_node_id(gw.node_id, gw.backend, gw.gateway)
    message = str(info.value)
    assert "12" in message and "15" in message


# --------------------------------------------------------------------------- #
# REQ-CAN-GATEWAY-OWN-ID-HEARD
# --------------------------------------------------------------------------- #

def test_scen_gateway_hears_its_own_id(ns, can_channel):
    """SCEN-GATEWAY-HEARS-ITS-OWN-ID.

    A gateway CANTransport at node id 13 on a backend that delivers one frame with
    src 13 during the start() listen: start() raises, names 13, and sends nothing
    (the only src-13 frame on the segment is the one the other node put there).
    On a backend that delivers none, start() succeeds, and after start a frame
    with src 13 arrives and own_src_seen is 1.
    """
    gw = CANTransport(channel=can_channel, backend="loopback", node_id=13,
                      gateway=True)
    gw.subscribe(ns.throttle_left, lambda msg: None)

    def _src13_during_listen():
        time.sleep(0.05)  # inside the 250 ms start() listen
        _state_from_node(can_channel, 13, ns.throttle_left)

    emitter = threading.Thread(target=_src13_during_listen, daemon=True)
    emitter.start()
    with pytest.raises(ValueError, match="13"):
        gw.start()
    emitter.join(timeout=5)
    assert gw.is_connected is False
    src13 = [arb for arb, _ in _sent(can_channel)
             if decode_arbitration_id(arb)[3] == 13]
    assert len(src13) == 1  # the other node's frame; the refused gateway sent none

    quiet = f"{can_channel}-quiet"
    gw2 = CANTransport(channel=quiet, backend="loopback", node_id=13, gateway=True)
    gw2.subscribe(ns.throttle_left, lambda msg: None)
    gw2.start()  # no src-13 frame during the listen: starts
    assert gw2.own_src_seen == 0
    _state_from_node(quiet, 13, ns.throttle_left)  # a src-13 frame after start
    assert gw2.own_src_seen == 1


# --------------------------------------------------------------------------- #
# REQ-CAN-HASH-COLLISION-SEND and -SUBSCRIBE
# --------------------------------------------------------------------------- #

def test_scen_collision_on_send_refused(ns):
    """SCEN-COLLISION-ON-SEND-REFUSED.

    An empty hash table, fx/882 claimed on it, then fx/5460 (whose hash is also
    0xd6cb). claim_namespace_hash for fx/5460 returns "collision", the table still
    maps 0xd6cb to fx/882, and nothing raises.
    """
    from composebus.transport import claim_namespace_hash, namespace_hash

    table: dict = {}
    assert claim_namespace_hash(table, ns.fx_882) == "new"
    assert namespace_hash(ns.fx_882) == FX_SHARED_HASH
    assert namespace_hash(ns.fx_5460) == FX_SHARED_HASH
    assert claim_namespace_hash(table, ns.fx_5460) == "collision"
    assert table[FX_SHARED_HASH] == ns.fx_882
    # UNTESTABLE-AS-WRITTEN (part): "composeio is not imported" cannot be checked
    # in the test process, where other tests load composeio. It is covered by
    # test_scen_import_without_composeio in test_gateway_envelope.py, which runs
    # the helpers in a process that blocks composeio.


def test_scen_same_name_send_is_not_collision(ns):
    """SCEN-SAME-NAME-SEND-IS-NOT-COLLISION.

    An empty table, claim_namespace_hash called twice for fx/882: "new", then
    "known", and the table holds one entry.
    """
    from composebus.transport import claim_namespace_hash

    table: dict = {}
    assert claim_namespace_hash(table, ns.fx_882) == "new"
    assert claim_namespace_hash(table, ns.fx_882) == "known"
    assert len(table) == 1


def test_scen_collision_on_subscribe_refused(ns):
    """SCEN-COLLISION-ON-SUBSCRIBE-REFUSED.

    Two empty tables. On the first, fx/882 then fx/5460; on the second, fx/5460
    then fx/882. The second call on each returns "collision", and each table maps
    0xd6cb to the name claimed first.
    """
    from composebus.transport import claim_namespace_hash

    first: dict = {}
    assert claim_namespace_hash(first, ns.fx_882) == "new"
    assert claim_namespace_hash(first, ns.fx_5460) == "collision"
    assert first[FX_SHARED_HASH] == ns.fx_882

    second: dict = {}
    assert claim_namespace_hash(second, ns.fx_5460) == "new"
    assert claim_namespace_hash(second, ns.fx_882) == "collision"
    assert second[FX_SHARED_HASH] == ns.fx_5460


def test_scen_subscribe_after_send_refused():
    """SCEN-SUBSCRIBE-AFTER-SEND-REFUSED.

    Reads the source of CANTransport.send and CANTransport.subscribe. Each calls
    claim_namespace_hash before it records a name or sends a frame, and neither
    assigns the hash table directly.
    """
    send_src = inspect.getsource(CANTransport.send)
    subscribe_src = inspect.getsource(CANTransport.subscribe)

    # Source-text check: the ordering is read off the text of each method.
    assert "claim_namespace_hash(" in send_src
    assert "claim_namespace_hash(" in subscribe_src
    assert send_src.index("claim_namespace_hash(") < send_src.index("encode_arbitration_id(")
    assert subscribe_src.index("claim_namespace_hash(") < subscribe_src.index("self._subs")
    assert not re.search(r"_hash_to_ns\s*\[[^\]]*\]\s*=", send_src)
    assert not re.search(r"_hash_to_ns\s*\[[^\]]*\]\s*=", subscribe_src)


# --------------------------------------------------------------------------- #
# REQ-CAN-NODE-ID-ZERO
# --------------------------------------------------------------------------- #

def test_scen_node_id_zero_refused_on_real_backend():
    """SCEN-NODE-ID-ZERO-REFUSED-ON-REAL-BACKEND (acceptance test R9).

    node_id 0, backend "socketcan", gateway True: ValueError naming 12 to 15.
    """
    from composebus.transport_contract import require_gateway_node_id

    with pytest.raises(ValueError) as info:
        require_gateway_node_id(0, "socketcan", True)
    message = str(info.value)
    assert "12" in message and "15" in message


def test_scen_node_id_zero_allowed_on_loopback(can_channel):
    """SCEN-NODE-ID-ZERO-ALLOWED-ON-LOOPBACK.

    A gateway transport on the loopback backend with node_id 0:
    require_gateway_node_id(0, "loopback", gateway=True) returns without raising.
    """
    from composebus.transport_contract import require_gateway_node_id

    gw = CANTransport(channel=can_channel, backend="loopback", node_id=0,
                      gateway=True)
    assert require_gateway_node_id(gw.node_id, gw.backend, gw.gateway) is None


def test_scen_ordinary_node_at_zero_allowed():
    """SCEN-ORDINARY-NODE-AT-ZERO-ALLOWED.

    node_id 0, backend "socketcan", gateway False: returns without raising.
    """
    from composebus.transport_contract import require_gateway_node_id

    assert require_gateway_node_id(0, "socketcan", False) is None


# --------------------------------------------------------------------------- #
# REQ-CAN-OVERSIZE-STATE
# --------------------------------------------------------------------------- #

def test_scen_eight_byte_state_sent(ns, can_channel):
    """SCEN-EIGHT-BYTE-STATE-SENT.

    The loopback CAN transport (LINK-CAN-CLASSIC, 8 bytes) sends a STATE whose
    encoded value is 8 bytes: one frame, oversize_refused stays 0.
    """
    tr = CANTransport(channel=can_channel, backend="loopback", node_id=3)
    tr.send(BusMessage(namespace=ns.throttle_left, type=MessageType.STATE,
                       value=b"\x01" * 8, scope="global"))
    assert len(_sent(can_channel)) == 1
    assert tr.oversize_refused == 0


def test_scen_nine_byte_state_refused(ns, can_channel):
    """SCEN-NINE-BYTE-STATE-REFUSED.

    The loopback CAN transport (8-byte link) is given a STATE on throttle/left with
    a 9-byte encoded value, and an EVENT on throttle/right, a state namespace,
    with a 9-byte payload. No frame is sent for either, and no shorter frame
    stands in for either: oversize_refused is 2.
    """
    tr = CANTransport(channel=can_channel, backend="loopback", node_id=3)
    tr.send(BusMessage(namespace=ns.throttle_left, type=MessageType.STATE,
                       value=b"\x01" * 9, scope="global"))
    tr.send(BusMessage(namespace=ns.throttle_right, type=MessageType.EVENT,
                       value=b"\x01" * 9, scope="global", event_type="ping"))
    assert _sent(can_channel) == []
    assert tr.oversize_refused == 2


# --------------------------------------------------------------------------- #
# REQ-CAN-PREFIX-ON-NARROW-LINK
# --------------------------------------------------------------------------- #

def test_scen_prefixes_on_narrow_and_unknown_links(link_for):
    """SCEN-PREFIXES-ON-NARROW-AND-UNKNOWN-LINKS.

    prefixes_allowed on the five fixture declarations: LINK-CAN-CLASSIC (8 bytes),
    LINK-UART (unknown), LINK-PEER-JSON (65536), LINK-IN-PROCESS (sys.maxsize) and
    LINK-MQTT (268435455) give False, False, True, True, True.
    """
    from composebus.transport_contract import prefixes_allowed

    names = ["LINK-CAN-CLASSIC", "LINK-UART", "LINK-PEER-JSON",
             "LINK-IN-PROCESS", "LINK-MQTT"]
    assert [prefixes_allowed(link_for(n)) for n in names] == [
        False, False, True, True, True]
    # UNTESTABLE-AS-WRITTEN (part): "so the prefix route of
    # ROUTE-GW-THROTTLE-PREFIX-STATE would be refused over the first two only" is
    # the bridge's refusal (CMP-BRIDGE-CORE, REQ-BRIDGE-ALLOW-PREFIXES-OPTION),
    # outside the gateway-identity component. Not asserted here.


# --------------------------------------------------------------------------- #
# REQ-CAN-RELAYED-SEND-FROM-GATEWAY-ID
# --------------------------------------------------------------------------- #

def test_scen_can_relayed_send_from_ordinary_node(ns, can_channel):
    """SCEN-CAN-RELAYED-SEND-FROM-ORDINARY-NODE.

    An ordinary CAN loopback transport (gateway False, node 3) and a gateway one
    (gateway True, node 12) on one segment. Two STATEs on throttle/left: one with
    gw "br1" and one with gw "". The node-3 transport is asked to send each, and
    the node-12 transport the relayed one. Node 3 sends one frame (the native
    STATE) and refuses the relayed one (relayed_send_refused 1); node 12 sends one
    frame, with src 12.
    """
    low = CANTransport(channel=can_channel, backend="loopback", node_id=3,
                       gateway=False)
    gateway = CANTransport(channel=can_channel, backend="loopback", node_id=12,
                           gateway=True)
    relayed = BusMessage(namespace=ns.throttle_left, type=MessageType.STATE,
                         value=1, gw="br1", scope="global")
    native = BusMessage(namespace=ns.throttle_left, type=MessageType.STATE,
                        value=1, gw="", scope="global")

    low.send(relayed)
    low.send(native)
    gateway.send(relayed)

    srcs = [decode_arbitration_id(arb)[3] for arb, _ in _sent(can_channel)]
    assert srcs.count(3) == 1
    assert srcs.count(12) == 1
    assert len(srcs) == 2
    assert low.relayed_send_refused == 1


# --------------------------------------------------------------------------- #
# REQ-CAN-TRANSPORT-DECLARATION
# --------------------------------------------------------------------------- #

def test_scen_can_rate_from_bitrate(can_channel):
    """SCEN-CAN-RATE-FROM-BITRATE.

    A CANTransport on the loopback backend built with bitrate 500000 declares
    max_send_msgs_per_s 1250, max_payload_bytes 8, carries_source False and
    carries_seq False. One built with no bitrate declares max_send_msgs_per_s
    None. Both have is_can_backend True and backend "loopback", and read
    controller_state, tec, rec and restart_count as None.
    """
    with_rate = CANTransport(channel=can_channel, backend="loopback",
                             bitrate=500000)
    no_rate = CANTransport(channel=can_channel, backend="loopback")

    link = with_rate.profile.link
    assert link.max_send_msgs_per_s == 1250
    assert link.max_payload_bytes == 8
    assert link.carries_source is False
    assert link.carries_seq is False
    assert no_rate.profile.link.max_send_msgs_per_s is None

    for tr in (with_rate, no_rate):
        assert tr.is_can_backend is True
        assert tr.backend == "loopback"
        assert tr.controller_state is None
        assert tr.tec is None
        assert tr.rec is None
        assert tr.restart_count is None


# --------------------------------------------------------------------------- #
# REQ-RELAYED-DETERMINATION and REQ-PRESENT-AT-CAN, as a CAN receiver sees them
# --------------------------------------------------------------------------- #

def test_scen_relayed_by_can_gateway_id(ns, can_channel):
    """SCEN-RELAYED-BY-CAN-GATEWAY-ID.

    A CAN loopback transport on a bus receives frames for throttle/left with
    src 13, 11 and 0. Each decoded message's arrived_via names its src ("can:13",
    "can:11", "can:0") and gw is "". via_gateway is True for src 13 only, and
    is_relayed agrees with it.
    """
    from composebus.transport import is_relayed

    bus = ComposeIOBus(bus_id="gw-relay-id")
    rx = CANTransport(channel=can_channel, backend="loopback", node_id=5)
    bus.attach_connector(rx, "global")
    rx.subscribe(ns.throttle_left, lambda msg: None)

    delivered: list = []

    def _record(msg):
        if msg.namespace == ns.throttle_left:
            delivered.append(msg)

    bus.on_message(_record)
    bus.start(announce_time=False)
    try:
        for src in (13, 11, 0):
            _state_from_node(can_channel, src, ns.throttle_left)
        by_via = {m.arrived_via: m for m in delivered}
        assert set(by_via) == {"can:13", "can:11", "can:0"}
        for via, expected in (("can:13", True), ("can:11", False), ("can:0", False)):
            msg = by_via[via]
            assert msg.gw == ""
            assert msg.via_gateway is expected
            assert is_relayed(msg) is expected
    finally:
        bus.stop()


def test_scen_relayed_by_second_can_transport(ns, can_channel):
    """SCEN-RELAYED-BY-SECOND-CAN-TRANSPORT.

    One bus with two CAN loopback transports: "can" on one segment and "can-b" on
    another. "can-b" receives src 13 and 11; "can" receives src 13. The messages
    carry arrived_via "can-b:13", "can-b:11" and "can:13" and gw "". via_gateway
    and is_relayed are true for "can-b:13" and "can:13" and false for "can-b:11".
    """
    from composebus.transport import is_relayed

    bus = ComposeIOBus(bus_id="gw-second")
    chan_a = can_channel
    chan_b = f"{can_channel}-b"
    can_a = CANTransport(channel=chan_a, backend="loopback", node_id=5)
    can_b = CANTransport(channel=chan_b, backend="loopback", node_id=5,
                         transport_id="can-b")
    bus.attach_connector(can_a, "global")
    bus.attach_connector(can_b, "remote")
    can_a.subscribe(ns.throttle_left, lambda msg: None)
    can_b.subscribe(ns.throttle_left, lambda msg: None)

    delivered: list = []

    def _record(msg):
        if msg.namespace == ns.throttle_left:
            delivered.append(msg)

    bus.on_message(_record)
    bus.start(announce_time=False)
    try:
        _state_from_node(chan_b, 13, ns.throttle_left)
        _state_from_node(chan_b, 11, ns.throttle_left)
        _state_from_node(chan_a, 13, ns.throttle_left)
        by_via = {m.arrived_via: m for m in delivered}
        assert set(by_via) == {"can-b:13", "can-b:11", "can:13"}
        for via, expected in (("can-b:13", True), ("can-b:11", False),
                              ("can:13", True)):
            msg = by_via[via]
            assert msg.gw == ""
            assert msg.via_gateway is expected
            assert is_relayed(msg) is expected
    finally:
        bus.stop()


def test_scen_present_at_over_can(ns, can_channel):
    """SCEN-PRESENT-AT-OVER-CAN.

    Two CAN loopback transports on one segment. The receiving side has a
    subscriber on throttle/left and a bus. The sending side sends a STATE with
    present_at 5 s after its bus time (bus time 1000.0, so 1005.0). The frame
    carries no present_at, the receiving side's message has present_at None and
    reaches the subscriber at once, and the sender's profile.link declares
    carries_present_at False.
    """
    bus = ComposeIOBus(bus_id="gw-present-can", clock=lambda: 1000.0)
    rx = CANTransport(channel=can_channel, backend="loopback", node_id=4)
    bus.attach_connector(rx, "global")

    received: list = []
    rx.subscribe(ns.throttle_left, received.append)

    delivered: list = []

    def _record(msg):
        if msg.namespace == ns.throttle_left:
            delivered.append(msg)

    bus.on_message(_record)
    bus.start(announce_time=False)
    try:
        tx = CANTransport(channel=can_channel, backend="loopback", node_id=3)
        tx.send(BusMessage(namespace=ns.throttle_left, type=MessageType.STATE,
                           value=1, scope="global", present_at=1005.0))
        # The subscriber has the message before send() returns: it acts at once.
        assert len(received) == 1
        assert len(delivered) == 1
        assert delivered[0].present_at is None
        assert tx.profile.link.carries_present_at is False
    finally:
        bus.stop()
