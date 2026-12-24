"""An id that the bus refuses: the message says what to do instead."""
from __future__ import annotations

import pytest

from composebus.transport import BusMessage, MessageType
from composebus.transport_local import LocalTransport


class Plain(LocalTransport):
    """A transport as somebody writes it: its own __init__, and no id of its own."""

    def __init__(self):
        super().__init__()


class Passes(LocalTransport):
    """The first advice: its __init__ passes the id on."""

    def __init__(self, transport_id):
        super().__init__(transport_id=transport_id)


class OwnKind(Plain):
    """The second advice: a kind of its own."""

    kind = "own"


def test_a_second_transport_with_the_same_id_is_refused_and_the_advice_works(bus):
    bus.attach_connector(Plain())
    with pytest.raises(ValueError, match="already attached") as refused:
        bus.attach_connector(Plain())
    assert "super().__init__(transport_id=...)" in str(refused.value) and "`kind`" in str(refused.value)
    bus.attach_connector(Passes("second"))
    bus.attach_connector(OwnKind())
    assert set(bus.attachments().transports) == {"inproc", "second", "own"}


def test_setting_a_transport_id_is_refused_and_says_what_to_do():
    class Sets(LocalTransport):
        def __init__(self):
            super().__init__()
            self.transport_id = "mine"
    with pytest.raises(AttributeError) as refused:
        Sets()
    assert "super().__init__(transport_id=...)" in str(refused.value) and "`kind`" in str(refused.value)


@pytest.mark.parametrize("bridge_id", ["MyBridge_01", "br_1", "ninechars", "Br1", "br:1", "", None, 5], ids=repr)
def test_a_bridge_id_that_no_message_can_carry_is_refused(bus, bridge_id):
    before = bus.attachments()
    with pytest.raises(ValueError, match="1 to 8 characters from"):
        bus.attach_bridge(bridge_id, lambda name: True)
    assert bus.attachments() is before


@pytest.mark.parametrize("bridge_id", ["b", "br-1", "12345678"])
def test_a_bridge_id_that_a_message_can_carry_is_taken(bus, bridge_id):
    assert BusMessage(namespace="a", type=MessageType.STATE, gw=bridge_id).gw == bridge_id
    bus.attach_bridge(bridge_id, lambda name: True)
    assert set(bus.attachments().bridges) == {bridge_id}
