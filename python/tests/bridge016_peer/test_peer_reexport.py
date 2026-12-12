"""Acceptance tests for the peer transport: the composeio side of the move (composeio needed).

Covers REQ-PEER-REEXPORT-IN-COMPOSEIO, REQ-PEER-CAN-ADAPTER-FAMILY-STAYS and the CanBridge
scenario of the guard (REQ-PEER-ACTUATION-GUARD-READS-RELAYED). Scenario ids are quoted in each
docstring. Names the peer transport adds are imported inside the test bodies.
"""

from __future__ import annotations

import importlib


def test_scen_reexport_is_the_same_object(peer_all_8b41951):
    """SCEN-PEER-REEXPORT-IS-THE-SAME-OBJECT: no name of composeio.peer at 8b41951 is missing,
    the composeio.peer submodules stay importable, and each moved name is the same object as its
    composebus.peer home."""
    import composeio.peer as cp

    missing = [name for name in peer_all_8b41951 if not hasattr(cp, name)]
    assert missing == []
    for sub in ("hub", "link", "frame", "buffer", "mirror", "critical", "provenance"):
        importlib.import_module(f"composeio.peer.{sub}")

    from composebus.peer.hub import PeerHub
    from composebus.peer.link import PeerLink
    from composebus.peer.critical import CriticalAckOrigin, CriticalAcker
    from composebus.peer.provenance import ActuationGuard
    from composebus.peer.mirror import Resolution
    from composebus.transport import is_relayed

    assert cp.PeerHub is PeerHub
    assert cp.PeerLink is PeerLink
    assert cp.CriticalAckOrigin is CriticalAckOrigin
    assert cp.CriticalAcker is CriticalAcker
    assert cp.ActuationGuard is ActuationGuard
    assert cp.Resolution is Resolution
    assert cp.is_relayed is is_relayed


def test_scen_can_family_imports_from_composebus():
    """SCEN-PEER-CAN-FAMILY-IMPORTS-FROM-COMPOSEBUS: each name the CAN adapters import through
    the composeio paths is the same object as its composebus home. The CAN adapter modules
    import, and the names canbridge.py takes from composeio.peer.provenance (is_relayed, stamp,
    prefixed_source) are the composebus.peer ones.

    Not testable as the scenario is written: the first clause is that the CAN test files of tests/peer
    at 8b41951 pass after the move. Those files are in the repository's root tests folder, not
    these, and running them is the composeio suite's job. This test checks the identity
    clause, which is the one that fails if the move breaks an import."""
    import composeio.bus as c_bus
    import composeio.peer.canbridge  # noqa: F401  (the adapter imports)
    import composeio.peer.canmap  # noqa: F401
    import composeio.peer.mockcan  # noqa: F401
    import composeio.peer.provenance as c_prov
    import composeio.transport as c_transport
    import composeio.transport_contract as c_contract
    import composebus.bus as b_bus
    import composebus.peer.provenance as b_prov
    import composebus.transport as b_transport
    import composebus.transport_contract as b_contract

    pairs = [
        (c_transport.BusMessage, b_transport.BusMessage),
        (c_transport.MessageType, b_transport.MessageType),
        (c_transport.Transport, b_transport.Transport),
        (c_contract.FarSide, b_contract.FarSide),
        (c_contract.TransportProfile, b_contract.TransportProfile),
        (c_bus.is_pattern, b_bus.is_pattern),
        (c_prov.is_relayed, b_transport.is_relayed),
        (c_prov.stamp, b_prov.stamp),
        (c_prov.prefixed_source, b_prov.prefixed_source),
    ]
    for got, want in pairs:
        assert got is want, got


def test_scen_canbridge_frame_from_a_gateway_node_id():
    """SCEN-CANBRIDGE-FRAME-FROM-A-GATEWAY-NODE-ID: two CanBridges, each attached under the
    default transport_id canbridge, the first with actuation_allow ["throttle/left"] and the second
    with the empty default, each on a bus whose guard protects throttle/left.

    Not testable as the scenario is written: the frame clauses (a frame from src 13, the gateway node id, and a
    frame from src 7; via_gateway True for 13 and False for 7; "relayed" absent from every data
    dict; the actuator firing on the first bus and both frames refused not-allowed on the second)
    need a CAN frame whose source node id is in the arbitration id. The spec gives the gateway
    node id range and the id counter, not the arbitration layout, and this tree's CanBridge sets
    no via_gateway from a source (its 0.1.6 change lands as its own change, REQ-PEER-CAN-ADAPTER-
    FAMILY-STAYS). Only the table and transport_id clauses are written here."""
    from composebus.bus import ComposeIOBus
    from composebus.peer.provenance import ActuationGuard
    from composeio.peer.canbridge import CanBridge
    from composeio.peer.canmap import CanIdRegistry
    from composeio.peer.mockcan import MockCanBus

    bus_on = ComposeIOBus(bus_id="can-on")
    bus_off = ComposeIOBus(bus_id="can-off")
    bridge_on = CanBridge(CanIdRegistry(), MockCanBus(), actuation_allow=["throttle/left"])
    bridge_off = CanBridge(CanIdRegistry(), MockCanBus())
    bus_on.attach_connector(bridge_on, "global")
    bus_off.attach_connector(bridge_off, "global")
    guard_on = ActuationGuard(bus_on)
    guard_off = ActuationGuard(bus_off)
    guard_on.protect("throttle/left", lambda *a: None)
    guard_off.protect("throttle/left", lambda *a: None)
    try:
        bus_on.start(announce_time=False)
        bus_off.start(announce_time=False)
        assert bridge_on.transport_id == "canbridge"
        assert bridge_off.transport_id == "canbridge"
        assert bridge_on.actuation_allow == ("throttle/left",)
        assert bridge_off.actuation_allow == ()
    finally:
        bus_on.stop()
        bus_off.stop()
