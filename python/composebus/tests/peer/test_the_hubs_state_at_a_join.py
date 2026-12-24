"""What an edge finds when it joins: the hub's state is in the link's mirror, and only later changes reach the edge's bus.
A name is there only if the hub's bus would send the hub a publish of it, so a name declared LOCAL is not."""
from __future__ import annotations

import time

import pytest

from composebus.bus import ComposeIOBus
from composebus.namespace import Scope
from composebus.peer import PeerHub, PeerLink
from composebus.transport_local import LocalTransport


def until(true, timeout: float = 10.0) -> bool:
    end = time.monotonic() + timeout
    while not true() and time.monotonic() < end:
        time.sleep(0.02)
    return true()


@pytest.fixture
def pair():
    """-> a hub, its bus, a link that is not started yet, and its bus."""
    house, kitchen = ComposeIOBus(bus_id="house"), ComposeIOBus(bus_id="kitchen")
    hub = PeerHub()
    house.attach_connector(hub)
    house.start(announce_time=False)
    link = PeerLink("127.0.0.1", hub.port, ["house/*"], backoff_initial=0.05, backoff_max=0.1)
    kitchen.attach_connector(link)
    yield hub, house, link, kitchen
    kitchen.stop()
    house.stop()


def test_the_hubs_state_is_in_the_mirror_and_only_later_changes_reach_the_edges_bus(pair):
    hub, house, link, kitchen = pair
    called = []
    kitchen.subscribe("house/mode", lambda name, new, old: called.append(new))
    house.publish_state("house/mode", "before the join")
    kitchen.start(announce_time=False)
    assert link.wait_ready()
    assert link.resolve_state("house/mode").value == "before the join"
    assert kitchen.get_state("house/mode") is None and called == []

    hub.sever_all()
    house.publish_state("house/mode", "while it was away")
    assert until(lambda: link.reconnect_count == 1 and link.is_connected)
    assert link.resolve_state("house/mode").value == "while it was away"
    assert kitchen.get_state("house/mode") is None and called == []

    house.publish_state("house/mode", "later")
    assert until(lambda: called == ["later"])
    assert kitchen.get_state("house/mode") == link.resolve_state("house/mode").value == "later"


def test_the_edges_state_reaches_the_hubs_bus_also_after_an_outage(pair):
    _, house, link, kitchen = pair
    kitchen.publish_state("kitchen/light", "first")
    kitchen.publish_state("kitchen/light", "last")       # the link is not up: the latest value is kept
    kitchen.start(announce_time=False)
    assert until(lambda: house.get_state("kitchen/light") == "last")


def a_name_of_each_scope(bus, at: str) -> None:
    for scope in Scope:
        bus.register_namespace(f"{at}/{scope.value}", "json", scope=scope)
        bus.publish_state(f"{at}/{scope.value}", "a value")


def test_a_local_name_is_not_there_at_the_first_join(pair):
    _, house, link, kitchen = pair
    a_name_of_each_scope(house, "house")
    kitchen.start(announce_time=False)
    assert link.wait_ready()
    assert link.mirror.namespaces() == ["house/auto", "house/global"]
    assert link.resolve_state("house/local").status == "unresolved"


def test_a_local_name_is_not_there_after_a_reconnect(pair):
    hub, house, link, kitchen = pair
    kitchen.start(announce_time=False)
    assert link.wait_ready() and link.mirror.namespaces() == []
    hub.sever_all()
    a_name_of_each_scope(house, "house")
    assert until(lambda: link.reconnect_count == 1 and link.is_connected)
    assert {"house/auto", "house/global"} <= set(link.mirror.namespaces())
    assert link.resolve_state("house/local").status == "unresolved"


def test_a_local_name_is_not_there_when_the_edge_widens_its_scope(pair):
    _, house, link, kitchen = pair
    a_name_of_each_scope(house, "garden")
    kitchen.start(announce_time=False)
    assert link.wait_ready() and link.mirror.namespaces() == []
    link.subscribe_pattern("garden/*")
    assert link.mirror.namespaces() == ["garden/auto", "garden/global"]


def joined(scope_class: str, *others) -> tuple:
    """-> the names an edge finds when it joins a hub attached in this class, and the names that the bus then sends the hub."""
    house, hub, sent = ComposeIOBus(bus_id="house"), PeerHub(), []
    for other in others:
        house.attach_connector(other, "global")
    house.attach_connector(hub, scope_class)
    house.start(announce_time=False)
    kitchen, link = ComposeIOBus(bus_id="kitchen"), PeerLink("127.0.0.1", hub.port, ["house/*"])
    kitchen.attach_connector(link)
    try:
        a_name_of_each_scope(house, "house")
        kitchen.start(announce_time=False)
        assert link.wait_ready()
        hub.send = lambda msg: sent.append(msg.namespace) or True
        a_name_of_each_scope(house, "house")
        return link.mirror.namespaces(), sorted(sent)
    finally:
        kitchen.stop()
        house.stop()


def test_the_names_there_are_those_that_the_hub_is_sent_live_whatever_class_it_is_attached_in():
    found = {"global": joined("global"), "remote": joined("remote"), "local": joined("local"),
             "remote beside a global one": joined("remote", LocalTransport(transport_id="other"))}
    assert {case: live for case, (_, live) in found.items()} == {
        "global": ["house/auto", "house/global"], "remote": ["house/remote"],
        "local": ["house/auto", "house/global", "house/local", "house/remote"],
        "remote beside a global one": ["house/remote"]}
    assert {case: there for case, (there, _) in found.items()} == {case: live for case, (_, live) in found.items()}


def test_a_name_that_becomes_local_keeps_its_last_sent_value_in_a_mirror_that_has_it(pair):
    """The hub takes nothing back: this link goes on showing the last value it was sent, and a new link finds none."""
    hub, house, link, kitchen = pair
    house.publish_state("house/mode", "sent")
    kitchen.start(announce_time=False)
    assert link.wait_ready()
    house.ensure_namespace("house/mode", scope=Scope.LOCAL)
    house.publish_state("house/mode", "kept at home")
    hub.sever_all()
    assert until(lambda: link.reconnect_count == 1 and link.is_connected)
    assert link.resolve_state("house/mode").value == "sent"

    new = PeerLink("127.0.0.1", hub.port, ["house/*"], peer_id="new")
    new.start()
    try:
        assert new.wait_ready() and new.resolve_state("house/mode").status == "unresolved"
    finally:
        new.stop()
