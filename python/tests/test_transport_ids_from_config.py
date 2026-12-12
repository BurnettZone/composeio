"""Two connectors of one kind from config ([REQ-CONFIG-BUILT-TRANSPORT-IDS], composebus 0.1.6
[REQ-TRANSPORT-ID]).

A 0.1.6 bus refuses a second transport whose transport_id it already holds, so
a config that declares two connectors of one kind stood up in 0.1.5 and raised
ValueError in 0.1.6 until the registry gave each one its own id. Found by
an independent standup probe.
"""
from __future__ import annotations

import os

os.environ["COMPOSEIO_OVERLAY_ENV"] = "none"

import pytest

from composeio import transport_registry
from composeio.composeserver import standup


def test_two_mqtt_and_two_can_connectors_stand_up():
    result = standup(bus_id="two-of-each", connectors=[
        {"type": "mqtt", "broker": "a.invalid"},
        {"type": "can"},
        {"type": "mqtt", "broker": "b.invalid"},
        {"type": "can"},
    ])
    ids = sorted(result.bus.attachments().transports)
    assert ids == ["can", "can-2", "mqtt", "mqtt-2"], ids
    assert len(result.connectors) == 4
    assert [t.transport_id for t in result.connectors] == ["mqtt", "can", "mqtt-2", "can-2"]


def test_an_explicit_transport_id_is_kept():
    result = standup(bus_id="named", connectors=[
        {"type": "mqtt", "broker": "a.invalid", "transport_id": "shore"},
        {"type": "mqtt", "broker": "b.invalid"},
        {"type": "mqtt", "broker": "c.invalid"},
    ])
    assert [t.transport_id for t in result.connectors] == ["shore", "mqtt-2", "mqtt-3"]


def test_assign_transport_ids_is_per_kind_in_config_order_and_copies():
    specs = [{"type": "can"}, {"type": "MQTT"}, {"type": "can", "transport_id": "aft"},
             {"type": "can"}, {"type": "uart"}]
    out = transport_registry.assign_transport_ids(specs)
    assert [s.get("transport_id") for s in out] == [None, None, "aft", "can-3", None]
    assert all("transport_id" not in s for i, s in enumerate(specs) if i != 2), \
        "the caller's specs were written"


def test_a_generated_id_skips_an_id_another_connector_declares():
    """[REQ-CONFIG-BUILT-TRANSPORT-IDS]: an unnamed mqtt connector comes first and a second
    one declares "mqtt" explicitly. Before generated ids skipped explicit ones the first took the default id
    "mqtt" and the bus refused the second; now the first takes the next free
    suffix and both stand up."""
    result = standup(bus_id="r63", connectors=[
        {"type": "mqtt", "broker": "a.invalid"},
        {"type": "mqtt", "broker": "b.invalid", "transport_id": "mqtt"},
    ])
    assert [t.transport_id for t in result.connectors] == ["mqtt-2", "mqtt"]
    assert sorted(result.bus.attachments().transports) == ["mqtt", "mqtt-2"]


def test_generated_ids_skip_every_explicit_id_and_each_other():
    specs = [{"type": "can"}, {"type": "can"}, {"type": "can", "transport_id": "can-2"},
             {"type": "can", "transport_id": "can"}, {"type": "can"}]
    out = transport_registry.assign_transport_ids(specs)
    assert [s.get("transport_id") for s in out] == ["can-3", "can-4", "can-2", "can", "can-5"]


def test_two_explicit_ids_that_collide_are_still_refused_at_attach():
    with pytest.raises(ValueError, match="already attached"):
        standup(bus_id="r63-explicit", connectors=[
            {"type": "mqtt", "broker": "a.invalid", "transport_id": "shore"},
            {"type": "mqtt", "broker": "b.invalid", "transport_id": "shore"},
        ])


def test_negative_control_the_same_config_without_ids_is_refused():
    """The check bites: two connectors of one kind with ONE id are refused by
    the bus, which is the regression the registry fixes."""
    from composebus.bus import ComposeIOBus
    bus = ComposeIOBus(bus_id="nc")
    bus.attach_connector(transport_registry.build({"type": "can"}), "global")
    with pytest.raises(ValueError, match="already attached"):
        bus.attach_connector(transport_registry.build({"type": "can"}), "global")


@pytest.mark.parametrize("module,cls,kind", [
    ("composeio.transport_synthetic", "SyntheticTransport", "synthetic"),
    ("composeio.transport_replay", "ReplayTransport", "replay"),
    ("composeio.transport_http_relay", "HttpRelayTransport", "http-relay"),
    ("composeio.transport_mcp", "MCPConnector", "mcp"),
    ("composeio.transport_ws", "WSConnector", "ws"),
])
def test_no_transport_falls_back_to_the_base_kind(module, cls, kind):
    import importlib
    assert getattr(importlib.import_module(module), cls).kind == kind


def test_an_explicit_id_reaches_each_registry_type():
    for spec in ({"type": "mqtt", "broker": "a.invalid"}, {"type": "can"},
                 {"type": "uart", "port": "/dev/null"}, {"type": "mcp"}, {"type": "ws"}):
        t = transport_registry.build({**spec, "transport_id": "x1"})
        assert t is not None, spec
        assert t.transport_id == "x1", spec


@pytest.mark.parametrize("bad", ["", "a:b", 7, ["a", "b"], {"a": 1}])
def test_a_declared_id_the_bus_would_refuse_is_a_config_error_not_an_unreachable_backend(bad):
    """A bad `transport_id:` RAISES from build (a policy refusal), never the
    None + log that means "backend unreachable"."""
    with pytest.raises(transport_registry.TransportPolicyError, match="transport_id"):
        transport_registry.build({"type": "can", "transport_id": bad})


@pytest.mark.parametrize("bad", ["", "a:b", 7, ["a", "b"], {"a": 1}])
def test_a_declared_id_that_is_not_a_good_str_is_refused_through_standup(bad):
    """[REQ-CONFIG-BUILT-TRANSPORT-IDS] (found by an independent re-check): the
    config path runs assign_transport_ids BEFORE build, and it put every
    declared id into a set. A list or dict id then raised TypeError
    (unhashable) there, so the TransportIdError build() would have raised was
    never reached. Each declared id is now validated first."""
    with pytest.raises(transport_registry.TransportIdError, match="transport_id"):
        standup(bus_id="bad-id", connectors=[
            {"type": "mqtt", "broker": "a.invalid", "transport_id": bad}])


@pytest.mark.parametrize("bad", [["a", "b"], {"a": 1}])
def test_assign_transport_ids_refuses_an_unhashable_declared_id(bad):
    """The same refusal at assign_transport_ids itself, with a good connector
    before the bad one so the refusal is not an accident of order."""
    with pytest.raises(transport_registry.TransportIdError, match="transport_id"):
        transport_registry.assign_transport_ids(
            [{"type": "can"}, {"type": "can", "transport_id": bad}])
