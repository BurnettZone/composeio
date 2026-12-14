"""What an edge finds when it joins: the hub's state is in the link's mirror, and only later changes reach the edge's bus."""
from __future__ import annotations

import time

import pytest

from composebus.bus import ComposeIOBus
from composebus.peer import PeerHub, PeerLink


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
