"""Spec 109: identity, announce, connect, reconnect, will and stop."""
from __future__ import annotations

import ast
import json
import socket
from pathlib import Path

import pytest

from . import surface
from ._rig import FakeClock, state, wait_until

NOT_BUILT = "spec 109 core not built"
REPO = Path(__file__).resolve().parents[3]


def _online(payload):
    return json.loads(payload)["val"]["online"]


def run_client_id(rig):
    for bad in ("dev/s3-fp1", "a" * 32):
        clock = FakeClock()
        transport = rig.make_transport(clock)
        with pytest.raises(ValueError) as caught:
            rig.client(bad, clock=clock, transport=transport)
        assert bad in str(caught.value)
        assert transport.sent == [] and transport.attempts == []
    c, t, k = rig.started("cyd-0a1b2c")
    assert c.client_id() == "cyd-0a1b2c"
    c.stop()
    c.start()
    k.advance(0)
    assert c.client_id() == "cyd-0a1b2c"


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_client_id(rig):
    run_client_id(rig)


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_client_id_derivation():
    assert surface.derive_client_id("cyd", "00:00:5E:00:53:2A") == "cyd-00532a"


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_src_field(wire):
    monitor = wire.peer(listen="composeio/#")
    one, two = wire.started("app-1"), wire.started("app-2")
    surface.publish_state_from_module(one, "panel", "src/state", 1)
    surface.publish_event_from_module(one, "relay", "src/event", "go", {})
    surface.publish_state_from_module(two, "panel", "src/control", 1)
    wait_until(lambda: monitor.on("src/state") and monitor.on("src/event") and monitor.on("src/control"))
    assert monitor.on("src/state")[0][0]["src"] == "app-1"
    assert monitor.on("src/event")[0][0]["src"] == "app-1"
    assert monitor.on("src/control")[0][0]["src"] == "app-2"
    sources = {json.loads(p).get("src") for _, p, _, _ in monitor.got}
    assert not sources & {"panel", "relay"}


#: x-publishers-of-source of REQ-BCC-SRC-MIGRATION (Gnomon's tree; not scanned from here).
GNOMON_PUBLISHERS = (
    [f"gnomon/team_room/room_bus.py:{n}" for n in (747, 756, 773, 778, 854, 981, 1114, 1131)]
    + ["gnomon/team_room/browser_link.py:135"]
    + [f"gnomon/appshost/plugin_operator.py:{n}" for n in (368, 389)])


def _module_name_comparisons(files):
    """`<message>.source|src ==|!=|in "<text>"`: the message names are those of the spec's x-search."""
    found = []
    for path in files:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Compare):
                continue
            sides = [node.left, *node.comparators]
            reads = any(isinstance(s, ast.Attribute) and s.attr in ("source", "src")
                        and getattr(s.value, "id", getattr(s.value, "attr", None))
                        in ("msg", "message", "m", "bm") for s in sides)
            literals = []
            for s in sides:
                literals += s.elts if isinstance(s, (ast.Tuple, ast.List, ast.Set)) else [s]
            if reads and any(isinstance(x, ast.Constant) and isinstance(x.value, str) and x.value
                             for x in literals):
                found.append(f"{path.name}:{node.lineno}")
    return found


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_src_migration(tmp_path):
    planted = tmp_path / "planted_reader.py"
    planted.write_text('def on(msg):\n    return msg.source == "countdown"\n')
    assert _module_name_comparisons([planted]) == ["planted_reader.py:2"], "the scan is blind"

    roots = ("python/composeio", "python/composebus/composebus", "python/compose_plugins/compose_plugins",
             "services")
    files = [p for root in roots for p in (REPO / root).rglob("*.py")
             if "tests" not in p.parts and not p.name.startswith(("test_", "selftest"))]
    assert len(files) > 50, "the scan looked at almost nothing"
    assert _module_name_comparisons(files) == []

    listed = set(surface.gnomon_source_publishers())
    assert set(GNOMON_PUBLISHERS) - listed == set()


def _departures(connect, client_id):
    want = {"keepalive": 30, "clean_start": True, "session_expiry": 0, "client_id": client_id}
    return {k: connect[k] for k, v in want.items() if connect[k] != v}


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_connect_parameters(wire):
    from ._wire import paho, new_paho_client
    wire.started("app-1")
    assert _departures(wire.proxy.packets("CONNECT")[0], "app-1") == {}

    planted = new_paho_client(mqtt=paho, client_id="planted", protocol=paho.MQTTv5)
    planted.connect("127.0.0.1", wire.proxy.port, keepalive=60)
    planted.loop_start()
    try:
        wait_until(lambda: len(wire.proxy.packets("CONNECT")) == 2)
    finally:
        planted.disconnect()
        planted.loop_stop()
    assert _departures(wire.proxy.packets("CONNECT")[1], "planted") == {"keepalive": 60}


def run_reconnect_backoff(rig):
    c, t, k = rig.client()
    t.refuse_next = 7
    c.start()
    k.advance(200)
    gaps = [b - a for a, b in zip(t.attempts, t.attempts[1:])]
    assert gaps == pytest.approx([1, 2, 4, 8, 16, 30, 30])
    dropped_at = k.now()
    t.set_link(False)
    k.advance(5)
    assert len(t.attempts) == 9
    assert t.attempts[8] - dropped_at == pytest.approx(1)


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_reconnect_backoff(rig):
    run_reconnect_backoff(rig)


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_resubscribe(wire):
    from paho.mqtt.client import topic_matches_sub
    c = wire.started("app-1")
    c.subscribe("re/a", lambda m: None)
    c.subscribe("re/b", lambda m: None)
    c.subscribe_pattern("re/p/*", lambda m: None)
    wait_until(lambda: any("re/b" in f for s in wire.proxy.packets("SUBSCRIBE") for f in s["filters"]))
    before = len(wire.proxy.connections)
    wire.proxy.refuse = True
    wire.proxy.cut()
    wait_until(lambda: c.link_state() == "down")
    c.subscribe("re/c", lambda m: None)
    c.publish_state("re/held", 1)
    wire.proxy.refuse = False
    wait_until(lambda: wire.proxy.publishes("re/held"), timeout=20, what="the held message")
    conn = wire.proxy.connections[before]
    first_held = next(i for i, (n, f) in enumerate(conn.packets)
                      if n == "PUBLISH" and f["topic"].endswith("re/held"))
    filters = [x for n, f in conn.packets[:first_held] if n == "SUBSCRIBE" for x in f["filters"]]
    for name in ("re/a", "re/b", "re/c", "re/p/q"):
        assert any(topic_matches_sub(f, f"composeio/global/{name}") for f in filters), (name, filters)


def run_held_queue(rig):
    import time
    c, t, k = rig.started()
    t.refuse_all = True
    t.set_link(False)
    before = c.counters()
    for i in range(69):
        c.publish_state(f"held/{i}", i)
    started = time.monotonic()
    c.publish_state("held/69", 69)
    assert time.monotonic() - started < 1.0
    down_at = k.now()
    k.advance(5)
    after = c.counters()
    assert after["held_shed"] - before["held_shed"] == 6
    assert after["send_dropped_down"] - before["send_dropped_down"] == 1
    sent_before = len(t.sent)
    t.refuse_all = False
    k.advance(3)
    assert t.up
    flushed = list(dict.fromkeys(s.env["ns"] for s in t.sent[sent_before:]
                                 if s.env["ns"].startswith("held/")))
    assert flushed == [f"held/{i}" for i in range(6, 70)]
    # The beat due 5 s after the start is the one the outage covers; it is never sent later.
    assert not [b for b in t.named("_device/app-1/heartbeat")
                if b.t > down_at and 4.5 <= b.env["val"]["uptime_s"] <= 5.5], "the due beat was held"


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_held_queue(rig):
    run_held_queue(rig)


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_retained_reassert(wire):
    c = wire.started("app-1")
    got = []
    c.subscribe("ra/b", lambda m: got.append(surface.field(m, "val")))
    c.publish_state("ra/a", "mine-a")
    c.publish_state("ra/b", "mine-b")
    other = wire.peer()
    other.publish("ra/b", state("ra/b", "theirs", src="other"), retain=True)
    wait_until(lambda: "theirs" in got, what="the other client's live message")
    wire.proxy.refuse = True
    wire.proxy.cut()
    other.close()
    wire.peers.remove(other)
    wire.broker.stop()
    wire.broker.start()
    wire.proxy.refuse = False
    wait_until(lambda: c.counters()["connects"] == 2, timeout=40, what="the second connection")

    import time
    probe = wire.peer(listen="composeio/#")
    wait_until(lambda: probe.on("ra/a"), what="ra/a to be reasserted")
    time.sleep(0.5)
    value, retained = probe.on("ra/a")[-1]
    assert retained and value["val"] == "mine-a"
    assert probe.on("_device/app-1/health")[-1][0]["val"]["online"] is True
    assert probe.on("ra/b") == []
    assert c.counters()["connects"] == 2


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_lwt(wire):
    monitor = wire.peer(listen="composeio/#")
    node = wire.started("app-1")
    receiver = wire.started("watch-1")
    receiver.declare_node("lwt/value", "app-1")
    receiver.declare_interval("lwt/value", 1000)
    receiver.subscribe("lwt/value", lambda m: None)
    node.publish_state("lwt/value", 1)
    wait_until(lambda: surface.verdict_of(receiver, "lwt/value")[0] == "fresh")

    connect = wire.proxy.connections[0].of("CONNECT")[0]
    will = connect["will"]
    assert will["topic"] == "composeio/global/_device/app-1/health"
    assert (will["retain"], will["qos"], will["delay"], connect["level"]) == (True, 1, 0, 5)
    body = json.loads(will["payload"])
    assert (body["type"], body["val"]["online"], body["seq"], body["src"]) == ("state", False, 0, "app-1")

    wire.proxy.refuse = True
    conn = wire.proxy.connections[0]
    wire.proxy.cut()
    assert conn.of("DISCONNECT") == []
    wait_until(lambda: any(v["val"]["online"] is False for v, _ in monitor.on("_device/app-1/health")))
    wait_until(lambda: surface.verdict_of(receiver, "lwt/value")[0] == "node_silent", timeout=3,
               what="the receiver to read the node dead at once")

    wire.proxy.refuse = False
    control = wire.client("bad-will", will_override={"type": "heartbeat"})
    with pytest.raises(ValueError):
        control.start()


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_clean_stop(wire):
    monitor = wire.peer(listen="composeio/+/_device/+/health")
    stopped = wire.started("app-1")
    stopped.stop()
    conn = wire.proxy.connections[0]
    wait_until(lambda: conn.of("DISCONNECT"))
    assert conn.of("DISCONNECT")[0]["reason"] == 0
    names = [n for n, _ in conn.packets]
    assert names[-1] == "DISCONNECT"
    offline = [f for n, f in conn.packets if n == "PUBLISH"
               and f["topic"].endswith("_device/app-1/health") and _online(f["payload"]) is False]
    assert len(offline) == 1 and offline[0]["retain"]
    import time
    time.sleep(0.5)
    seqs = [v["seq"] for v, _ in monitor.on("_device/app-1/health") if v["val"]["online"] is False]
    assert len(seqs) == 1 and seqs[0] != 0, f"a will (seq 0) was published too: {seqs}"

    wire.started("app-2")
    wire.proxy.refuse = True
    wire.proxy.cut()
    wait_until(lambda: any(v["seq"] == 0 for v, _ in monitor.on("_device/app-2/health")),
               what="the control's will")


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_broker_port_default(monkeypatch):
    asked = []
    real = socket.getaddrinfo

    def record(host, port, *args, **kwargs):
        if host == "broker.example":
            asked.append(int(port))
            raise socket.gaierror("no such host in a test")
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", record)
    for address, port in (("broker.example", 1883), ("broker.example:1884", 1884)):
        asked.clear()
        client = surface.make_client("app-1", broker=address)
        client.start()
        try:
            wait_until(lambda: asked, what="a connection attempt")
        finally:
            client.stop()
        assert set(asked) == {port}


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_mqtt_version(wire, caplog):
    wire.proxy.refuse_v5 = True
    c = wire.client("app-1")
    with caplog.at_level("DEBUG"):
        c.start()
        wait_until(lambda: c.counters()["connect_failures"] >= 2, timeout=10, what="two failed attempts")
    connects = wire.proxy.packets("CONNECT")
    assert len(connects) >= 2 and {x["level"] for x in connects} == {5}
    assert connects[1]["at"] - connects[0]["at"] >= 0.9, "retried faster than the backoff"
    assert c.link_state() != "ok"
    assert len([r for r in caplog.records if "3.1.1" in r.getMessage()]) == 1
