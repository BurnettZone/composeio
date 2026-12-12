"""A plug-in child's frames enter the host bus through the kernel's
`publish_entry` (composebus 0.1.6, [REQ-BUS-PUBLISH-ENTRY]). Not locked.

The requirement's test, in two halves, each with its NEGATIVE CONTROL in this file:

* THE STAMP: a plug-in frame reaches an on_message callback with
  `arrived_via "plugin-<name>"`, and the guard finds `plugin-<name>` in the
  registry with no actuation consent. Fails when `publish_entry` is replaced
  by a plain local publish (the frame arrives looking native: the C1 hole).
* THE PATH: the same frame still reaches a global connector, the post-publish
  hooks and the message log, and a namespace whitelist that excludes the
  plug-in still refuses it. Fails when `publish_entry` is replaced by
  connector delivery (an alternative that was tried and withdrawn: stamped, but none of
  the four).

Each check returns the list of what is wrong, so a control can assert that
the check FAILS with its fault planted: a check that passes either way would
be a certifier, not an instrument.
"""
from __future__ import annotations

import pytest

from composebus.bus import ComposeIOBus
from composebus.transport import BusMessage, MessageType, Transport

from compose_plugins import runner as R
from phost_helpers import LONG, bench  # noqa: F401 - bench is a fixture
from wave2_helpers import wait_for

NS = "plugins/x/level"
SRC = "plugin:x"


class Wire(Transport):
    """A global connector that records what the host bus puts on the wire."""

    kind = "wire"

    def __init__(self):
        super().__init__()
        self.sent: list[BusMessage] = []

    def send(self, message):
        self.sent.append(message)

    def subscribe(self, namespace, callback):
        pass

    def subscribe_all(self, callback):
        pass

    def unsubscribe(self, namespace, callback):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    @property
    def is_connected(self):
        return True


def _host():
    bus = ComposeIOBus(bus_id="host")
    wire = Wire()
    bus.attach_connector(wire, "global")
    seen, hooked = [], []
    bus.on_message(lambda m: seen.append(m) if m.namespace == NS else None)
    bus.register_post_publish_hook(
        lambda ns, v: hooked.append((ns, v)) if ns == NS else None)
    bus.start(announce_time=False)
    return bus, wire, seen, hooked


def stamp_problems() -> list[str]:
    """What is wrong with the STAMP half; [] when it holds."""
    bus, wire, seen, hooked = _host()
    try:
        R.apply_to_bus(bus, BusMessage(namespace=NS, type=MessageType.STATE, value=1), SRC)
        problems = []
        if [m.arrived_via for m in seen] != ["plugin-x"]:
            problems.append(f"on_message saw arrived_via {[m.arrived_via for m in seen]}")
        if any(m.via_gateway for m in seen):
            problems.append("via_gateway set")
        allows = bus.attachments().transports.get("plugin-x")
        if allows is None:
            problems.append("plugin-x is not in the registry")
        elif allows(NS):
            problems.append("plugin-x gives actuation consent")
        return problems
    finally:
        bus.stop()


def path_problems() -> list[str]:
    """What is wrong with the PATH half; [] when it holds."""
    bus, wire, seen, hooked = _host()
    try:
        R.apply_to_bus(bus, BusMessage(namespace=NS, type=MessageType.STATE, value=1), SRC)
        problems = []
        out = [m for m in wire.sent if m.namespace == NS]
        if [(m.value, m.source, m.arrived_via) for m in out] != [(1, SRC, "")]:
            problems.append(f"global connector got {out!r}")
        if hooked != [(NS, 1)]:
            problems.append(f"post-publish hooks saw {hooked!r}")
        if [m.value for m in bus.message_log if m.namespace == NS] != [1]:
            problems.append("not in the message log")
        # A whitelist that excludes the plug-in refuses it.
        bus.ensure_namespace(NS).access_publish = ["someone-else"]
        seen.clear()
        R.apply_to_bus(bus, BusMessage(namespace=NS, type=MessageType.STATE, value=2), SRC)
        if bus.get_state(NS) == 2 or seen:
            problems.append("a whitelist that excludes the plug-in did not refuse it")
        return problems
    finally:
        bus.stop()


# --------------------------------------------------------------------------- #
# The two halves.
# --------------------------------------------------------------------------- #
def test_a_plugin_frame_reaches_on_message_stamped_and_without_consent():
    assert stamp_problems() == []


def test_a_plugin_frame_still_takes_the_whole_local_publish_path():
    assert path_problems() == []


# --------------------------------------------------------------------------- #
# Their negative controls.
# --------------------------------------------------------------------------- #
def _plain_local_publish(self, msg, transport_id):
    """The fault: what apply_to_bus did before publish_entry."""
    if msg.type is MessageType.STATE:
        self.publish_state(msg.namespace, msg.value, source=msg.source)
    else:
        self.publish_event(msg.namespace, msg.event_type, dict(msg.data or {}),
                           source=msg.source)


def _connector_delivery(self, msg, transport_id):
    """The fault: the withdrawn connector-delivery alternative, the frame handed to the
    bus on the incoming path of a connector with the entry's id."""
    handlers = []

    class Entry(R.PluginTransport):
        def subscribe_all(self, callback):
            handlers.append(callback)

    stand_in = Entry(transport_id[len("plugin-"):])
    self._wire_transport_incoming(stand_in)
    for h in handlers:
        h(msg)


def test_negative_control_a_plain_local_publish_fails_the_stamp(monkeypatch):
    monkeypatch.setattr(ComposeIOBus, "publish_entry", _plain_local_publish)
    problems = stamp_problems()
    assert any("on_message saw arrived_via ['']" in p for p in problems), problems
    assert path_problems() == []      # the fault is the stamp alone


def test_negative_control_connector_delivery_fails_the_path(monkeypatch):
    monkeypatch.setattr(ComposeIOBus, "publish_entry", _connector_delivery)
    problems = path_problems()
    for lost in ("global connector", "post-publish hooks", "message log", "whitelist"):
        assert any(lost in p for p in problems), (lost, problems)
    assert stamp_problems() == []     # connector delivery does stamp


# --------------------------------------------------------------------------- #
# The runner, end to end: a real child process.
# --------------------------------------------------------------------------- #
def test_a_running_plugin_child_frame_arrives_stamped_at_the_host(bench):  # noqa: F811
    plugin = bench.running()
    assert plugin.tag == "plugin:printer"
    assert "plugin-printer" in bench.bus.attachments().transports
    assert bench.bus.attachments().transports["plugin-printer"]("anything") is False
    stamps = []
    bench.bus.on_message(lambda m: stamps.append(m.arrived_via)
                         if m.namespace == "plugins/printer/done" else None)
    bench.do()
    assert wait_for(lambda: stamps, LONG)
    assert set(stamps) == {"plugin-printer"}


def test_a_restarted_plugin_reuses_its_entry(bench):  # noqa: F811
    first = R.plugin_transport(bench.bus, "printer")
    plugin = bench.running()
    assert R.plugin_transport(bench.bus, "printer") is first
    assert [t for t in bench.bus.connectors("local")
            if t.transport_id == "plugin-printer"] == [first]
    assert plugin.status == "running"


def test_an_entry_id_held_by_another_transport_refuses():
    bus = ComposeIOBus(bus_id="host")
    other = Wire()
    other._transport_id = "plugin-x"
    bus.attach_connector(other, "local")
    with pytest.raises(ValueError, match="not a plug-in's entry"):
        R.plugin_transport(bus, "x")


def test_apply_to_bus_takes_only_a_plugin_source():
    bus = ComposeIOBus(bus_id="host")
    with pytest.raises(ValueError, match="plugin:<name>"):
        R.apply_to_bus(bus, BusMessage(namespace=NS, type=MessageType.STATE, value=1), "x")
