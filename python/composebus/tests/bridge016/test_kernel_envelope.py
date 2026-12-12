"""The envelope fields of BusMessage, CMP-COMPOSEBUS-KERNEL.

Requirements: REQ-GW-FIELD-FORMAT, REQ-ENVELOPE-TTL-MS, REQ-ENVELOPE-PRESENT-AT,
REQ-BUS-MESSAGE-ARRIVAL-FIELDS. Each test is one scenario.
"""

import pytest

from composebus.transport import BusMessage, MessageType

from kernel_support import bus_time, same_fields

STATE = MessageType.STATE


# --- REQ-GW-FIELD-FORMAT ----------------------------------------------------

def test_scen_gw_id_length_bounds():
    # Imported here, not at module level: a name the 0.1.6 build does not yet
    # have must fail this one test, not stop collection of the whole suite.
    from composebus.transport import check_gateway_id

    # Scenario: the strings "", "a", "12345678", "123456789", "Br1", "br 1".
    for bad in ["", "123456789", "Br1", "br 1"]:
        with pytest.raises(ValueError) as info:
            check_gateway_id(bad)
        # "names the rule (1 to 8 characters from [a-z0-9-])"
        message = str(info.value)
        assert "8" in message and "a-z0-9" in message, message
    assert check_gateway_id("a") == "a"
    assert check_gateway_id("12345678") == "12345678"


def test_scen_gw_key_absent_when_unset(ns):
    name = ns["NS-THROTTLE-LEFT"]["name"]
    msg = BusMessage(namespace=name, type=STATE, value=1)
    assert "gw" not in msg.to_json()
    # A dict with no gw key reads back with gw "".
    raw = {"ns": name, "type": "state", "val": 1}
    assert "gw" not in raw
    assert BusMessage.from_json(raw).gw == ""


def test_scen_gw_key_written_when_set(ns):
    name = ns["NS-THROTTLE-LEFT"]["name"]
    msg = BusMessage(namespace=name, type=STATE, value=1, gw="br1")
    d = msg.to_json()
    assert d["gw"] == "br1"
    back = BusMessage.from_json(d)
    assert back.gw == "br1"
    same_fields(back, msg)


def test_scen_gw_value_refused(ns):
    name = ns["NS-FX-882"]["name"]
    # Built with a gw of the wrong type, and with one of the wrong length.
    for bad in (12, "123456789"):
        with pytest.raises(ValueError):
            BusMessage(namespace=name, type=STATE, value=1, gw=bad)
    # The dict to_json gives for a valid message, with its gw key set to a bad value.
    d = BusMessage(namespace=name, type=STATE, value=1).to_json()
    d["gw"] = "123456789"
    with pytest.raises(ValueError):
        BusMessage.from_json(d)


# --- REQ-ENVELOPE-TTL-MS ----------------------------------------------------

def test_scen_ttl_ms_written_when_set(ns):
    name = ns["NS-THROTTLE-LEFT-SETPOINT"]["name"]
    command = BusMessage(namespace=name, type=STATE, value=1, ttl_ms=350)
    d = command.to_json()
    assert d["ttl_ms"] == 350
    back = BusMessage.from_json(d)
    assert back.ttl_ms == 350
    same_fields(back, command)

    plain = BusMessage(namespace=name, type=STATE, value=1)
    d_plain = plain.to_json()
    assert "ttl_ms" not in d_plain
    assert BusMessage.from_json(d_plain).ttl_ms is None

    for bad in (-1, True, "350"):
        with pytest.raises(ValueError, match="ttl_ms"):
            BusMessage(namespace=name, type=STATE, value=1, ttl_ms=bad)


# --- REQ-ENVELOPE-PRESENT-AT ------------------------------------------------

def test_scen_present_at_absent(ns, make_bus):
    name = ns["NS-THROTTLE-LEFT"]["name"]
    msg = BusMessage(namespace=name, type=STATE, value=1)
    d = msg.to_json()
    assert "present_at" not in d
    assert BusMessage.from_json(d).present_at is None

    bus = make_bus()
    seen = []
    bus.on_message(seen.append)
    bus.start(announce_time=False)
    bus.send_message(msg)  # the publish call
    # The subscriber (an on_message monitor, which sees the envelope) received
    # the value before the publish call returned.
    received = [m for m in seen if m.namespace == name]
    assert len(received) == 1
    assert received[0].value == 1
    assert received[0].present_at is None


def test_scen_present_at_in_the_future(ns, make_bus):
    name = ns["NS-THROTTLE-LEFT"]["name"]
    bus = make_bus()
    bus.start(announce_time=False)
    future = bus_time(bus) + 5.0
    msg = BusMessage(namespace=name, type=STATE, value=1, present_at=future)
    d = msg.to_json()
    assert d["present_at"] == future
    back = BusMessage.from_json(d)
    assert back.present_at == future
    same_fields(back, msg)


@pytest.mark.parametrize(
    "bad",
    ["soon", float("nan"), float("inf"), float("-inf"), True, False],
    ids=["str", "nan", "inf", "neg-inf", "true", "false"],
)
def test_scen_present_at_not_a_number(ns, bad):
    name = ns["NS-THROTTLE-LEFT"]["name"]
    with pytest.raises(ValueError, match="present_at"):
        BusMessage(namespace=name, type=STATE, value=1, present_at=bad)
    d = BusMessage(namespace=name, type=STATE, value=1).to_json()
    d["present_at"] = bad
    with pytest.raises(ValueError, match="present_at"):
        BusMessage.from_json(d)


# --- REQ-BUS-MESSAGE-ARRIVAL-FIELDS -----------------------------------------

def test_scen_arrival_fields_through_a_json_round_trip(ns):
    name = ns["NS-THROTTLE-LEFT"]["name"]
    plain = BusMessage(namespace=name, type=STATE, value=1)
    stamped = BusMessage(namespace=name, type=STATE, value=1,
                         arrived_via="can:13", via_gateway=True)

    d_plain = plain.to_json()
    d_stamped = stamped.to_json()
    for d in (d_plain, d_stamped):
        assert "arrived_via" not in d
        assert "via_gateway" not in d

    back_plain = BusMessage.from_json(d_plain)
    back_stamped = BusMessage.from_json(d_stamped)
    assert back_plain.arrived_via == ""
    assert back_plain.via_gateway is False
    assert back_stamped.arrived_via == ""
    assert back_stamped.via_gateway is False

    skip = ("arrived_via", "via_gateway")
    same_fields(back_plain, plain, skip=skip)
    same_fields(back_stamped, stamped, skip=skip)
