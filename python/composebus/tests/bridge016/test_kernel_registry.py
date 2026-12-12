"""The bus's attachment registry, CMP-COMPOSEBUS-KERNEL.

Requirement: REQ-BUS-ATTACHMENT-REGISTRY. One test, one scenario.
"""

import pytest

from kernel_support import EdgeStub


def test_scen_attachment_registry_snapshot(ns, make_bus):
    left = ns["NS-THROTTLE-LEFT"]["name"]
    right = ns["NS-THROTTLE-RIGHT"]["name"]
    bus = make_bus(bus_id="k")
    edge = EdgeStub()
    bus.attach_connector(edge, "global")

    s1 = bus.attachments()
    assert set(s1.transports) == {"edge"}
    assert len(s1.bridges) == 0

    bus.attach_bridge("br1", lambda name: name == left, routes=lambda: (left,))
    s2 = bus.attachments()
    assert set(s2.bridges) == {"br1"}
    assert set(s2.transports) == {"edge"}
    assert s2.bridges["br1"](left) is True
    assert s2.bridges["br1"](right) is False
    # UNTESTABLE-AS-WRITTEN: the scenario says br1's routes are ("throttle/left",).
    # The specs give the snapshot's `bridges` as id to allows only, and names
    # routes() on the registry entry, with no reader on the snapshot. The route
    # tuple cannot be read through the named interface, so it is not asserted here.
    assert s2.transports["edge"](left) is True
    assert s2.transports["edge"](right) is False

    # A second attach under the same id is refused, and the registry is unchanged.
    with pytest.raises(ValueError, match="br1"):
        bus.attach_bridge("br1", lambda name: True)
    assert bus.attachments().bridges["br1"](right) is False

    bus.detach_bridge("br1")
    s3 = bus.attachments()
    assert set(s3.transports) == {"edge"}
    assert len(s3.bridges) == 0

    # A returned snapshot never changes.
    assert len(s1.bridges) == 0
    assert "br1" not in s1.bridges

    # on_attach ran once, with this bus, and the snapshot it read named "edge".
    assert len(edge.attach_records) == 1
    seen_bus, seen_snapshot = edge.attach_records[0]
    assert seen_bus is bus
    assert set(seen_snapshot.transports) == {"edge"}
