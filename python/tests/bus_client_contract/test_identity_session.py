"""Spec 109: identity, announce, connect, reconnect, will and stop."""
from __future__ import annotations

import ast
import json
import socket
from pathlib import Path

import pytest

from . import surface
from ._rig import FakeClock, state, wait_until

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


def test_scen_bcc_client_id(rig):
    run_client_id(rig)


def test_scen_bcc_client_id_derivation():
    assert surface.derive_client_id("cyd", "00:00:5E:00:53:2A") == "cyd-00532a"


def run_forward_is_own_publish(rig):
    """A forwarded message is the forwarder's publish: its own `src` and `seq`, the origin kept as
    provenance (`arrived_via`, `origin_src`); and a receiver never counts a forwarded beat as
    the node's, so the node's own beats still keep it alive."""
    from ._rig import beat
    names = ["fw/s", "_device/n1/heartbeat"]
    c, t, k = rig.started("fwd-1", export=names, **{"import": names})
    got = []
    for name in names:
        surface.internal_subscribe(c, name, got.append)
    for i in range(5):
        c.publish_state("fw/filler", i)
    t.deliver(state("fw/s", 5, src="other"))
    t.deliver(beat("n1", 1))
    for message in got[:2]:
        assert surface.accepted(surface.forward(c, message))
    out_s, out_b = t.named("fw/s")[-1].env, t.named("_device/n1/heartbeat")[-1].env
    assert (out_s["src"], out_s["origin_src"], out_s["arrived_via"]) == ("fwd-1", "other", "fake:0")
    assert (out_b["src"], out_b["origin_src"]) == ("fwd-1", "n1")
    seqs = [s.env["seq"] for s in t.sent]
    assert seqs == sorted(set(seqs)), "a forward reused a number"

    rx, rt, rk = rig.started("rx-fwd")
    rx.declare_node("fw/v", "n1")
    rx.declare_interval("fw/v", 1000)
    rx.subscribe("fw/v", lambda m: None)
    rt.deliver(state("fw/v", 1, src="n1"))
    for seq in (1, 2, 3):
        rt.deliver(beat("n1", seq))
        rk.advance(5)
    rt.deliver(dict(out_b))                     # the forwarder's copy reaches this receiver too
    for seq in range(4, 10):
        rt.deliver(beat("n1", seq))
        rk.advance(5)
    assert surface.verdict_of(rx, "fw/v")[0] == "fresh"


def test_scen_bcc_src_field(wire, rig):
    run_forward_is_own_publish(rig)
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


def _composebus_sources(module):
    """What the Python tier (composebus's ComposeIOBus, client id `app-1`) writes as the source of
    a state and an event that a module publishes."""
    import time
    from composebus.bus import ComposeIOBus
    from composebus.transport_local import LocalTransport
    seen = []
    transport = LocalTransport()
    transport.subscribe_all(seen.append)
    bus = ComposeIOBus(bus_id="app-1", global_transport=transport)
    bus.start()
    try:
        bus.publish_state("srcpy/state", 1, source=module)
        bus.publish_event("srcpy/event", "go", {}, source=module) if hasattr(bus, "publish_event") \
            else None
        time.sleep(0.1)
    finally:
        bus.stop()
    return {m.namespace: m.source for m in seen if m.namespace.startswith("srcpy/")}


NOT_YET_SRC = ("not met in substance: composebus's ComposeIOBus writes the module's "
               "source as `src`, not its client id; the publisher half of the migration is a later "
               "change")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=NOT_YET_SRC)
def test_scen_bcc_src_field__python_tier():
    sources = _composebus_sources("panel")
    assert sources and set(sources.values()) == {"app-1"}, sources


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=NOT_YET_SRC)
def test_scen_bcc_src_migration__publisher_half():
    assert _composebus_sources("countdown").get("srcpy/state") == "app-1"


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


def test_scen_bcc_reconnect_backoff(rig):
    run_reconnect_backoff(rig)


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


def run_slow_handler_never_blocks(rig):
    """A handler that takes long runs outside the client: a publish from another thread returns
    at once meanwhile, and so does the heartbeat timer."""
    import threading
    import time
    c, t, k = rig.started("slow-1")
    entered, release = threading.Event(), threading.Event()

    def slow(message):
        entered.set()
        release.wait(5)

    c.subscribe("sl/x", slow)
    worker = threading.Thread(target=t.deliver, args=(state("sl/x", 1),), daemon=True)
    worker.start()
    try:
        assert entered.wait(5), "the handler never ran"
        started = time.monotonic()
        assert surface.accepted(c.publish_state("sl/y", 1))
        k.advance(5)                        # the beat due meanwhile
        took = time.monotonic() - started
    finally:
        release.set()
        worker.join(5)
    assert took < 0.5, f"a publish waited {took:.2f} s on a handler"
    assert len(t.named("_device/slow-1/heartbeat")) == 2


def wire_slow_handler_keeps_beating(wire):
    """On MQTT, a 3 s handler holds up neither the heartbeat nor the network loop."""
    import time
    c = wire.started("slow-2", heartbeat_interval_s=1)
    beats = []
    monitor = wire.peer(listen="composeio/+/_device/slow-2/heartbeat")
    monitor.client.on_message = lambda cl, u, m: beats.append(time.monotonic())
    handled = []
    c.subscribe("sl/w", lambda m: (time.sleep(3), handled.append(1)))
    time.sleep(1.5)
    wire.peer().publish("sl/w", state("sl/w", 1, src="other"))
    time.sleep(4.5)
    gaps = [round(b - a, 2) for a, b in zip(beats, beats[1:])]
    assert handled, "the slow handler never ran: the check observed nothing"
    assert len(beats) >= 5 and max(gaps) < 1.8, gaps


def test_scen_bcc_held_queue(rig, request):
    run_held_queue(rig)
    run_slow_handler_never_blocks(rig)
    wire_slow_handler_keeps_beating(request.getfixturevalue("wire"))


@pytest.mark.parametrize("proxy_delay_s", [0.0, 0.02], ids=["direct", "slow-hop"])
def test_scen_bcc_retained_reassert(wire, proxy_delay_s):
    # `slow-hop` holds each packet app-1 sends, as a loaded machine does: a peer that talks to the
    # broker directly then outruns app-1, which is the order this scenario must not depend on.
    import time
    wire.proxy.delay_s = proxy_delay_s
    c = wire.started("app-1")
    got = []
    c.subscribe("ra/b", lambda m: got.append((surface.field(m, "val"), surface.field(m, "retained"))))
    c.subscribe("ra/c", lambda m: got.append((surface.field(m, "val"), surface.field(m, "retained"))))
    c.publish_state("ra/a", "mine-a")
    c.publish_state("ra/b", "mine-b")
    c.publish_state("ra/c", "mine-c")
    # The broker holds app-1's three values before the other client publishes: so it has app-1's
    # filters too (sent before them on the same link), and the other's `ra/b` is newer than app-1's
    # and reaches app-1 live. Were it stored first, app-1 would read it as a retained copy older
    # than its own `mine-b`, and reasserting `mine-b` would then be right.
    landed = wire.peer(listen="composeio/global/ra/#")
    wait_until(lambda: [v["val"] for n in ("ra/a", "ra/b", "ra/c") for v, _ in landed.on(n)]
               == ["mine-a", "mine-b", "mine-c"], what="the broker to hold app-1's three values")
    landed.close()
    wire.peers.remove(landed)
    other = wire.peer()
    other.publish("ra/b", state("ra/b", "theirs", src="other"), retain=True)
    wait_until(lambda: ("theirs", False) in got, what="the other client's live message")
    wire.proxy.refuse = True
    wire.proxy.cut()
    other.close()
    wire.peers.remove(other)
    wire.broker.stop()
    wire.broker.start()                     # the fixture's broker keeps nothing over a restart
    # Meanwhile, while app-1 is away, a second client publishes `ra/c` (the scenario's `b`).
    meanwhile = wire.peer()
    meanwhile.publish("ra/c", state("ra/c", "theirs-c", src="other-2"), retain=True)
    wire.proxy.refuse = False
    wait_until(lambda: c.counters()["connects"] == 2, timeout=40, what="the second connection")

    second = wire.proxy.connections[-1]
    # The reassert waits for the resubscription's retained copies: let it reach the broker before
    # the probe asks the broker what it holds (a probe there first sees the live copy, retain 0).
    wait_until(lambda: [f for n, f in second.packets if n == "PUBLISH" and f["topic"].endswith("/ra/a")],
               what="the reassert of ra/a to pass the proxy")
    time.sleep(0.3)
    probe = wire.peer(listen="composeio/#")
    wait_until(lambda: probe.on("ra/a"), what="ra/a to be reasserted")
    time.sleep(0.5)
    value, retained = probe.on("ra/a")[-1]
    assert retained and value["val"] == "mine-a"
    assert probe.on("_device/app-1/health")[-1][0]["val"]["online"] is True
    # app-1 sent no `ra/b` after the reconnect (the wire), and the broker holds none (its view).
    assert not [f for n, f in second.packets if n == "PUBLISH" and f["topic"].endswith("/ra/b")]
    assert probe.on("ra/b") == []
    assert c.counters()["connects"] == 2
    # The value published meanwhile is the broker's still, and app-1 never sent `ra/c` again.
    assert [(v["val"], r) for v, r in probe.on("ra/c")] == [("theirs-c", True)]
    assert not [f for n, f in second.packets if n == "PUBLISH" and f["topic"].endswith("/ra/c")]


def test_scen_bcc_lwt(wire):
    monitor = wire.peer(listen="composeio/#")
    node = wire.started("app-1")
    # The receiver is on its own link, straight to the broker, which the cut does not touch: only
    # the will can tell it that the node died.
    receiver = surface.make_client("watch-1", broker=f"127.0.0.1:{wire.broker.port}")
    wire.clients.append(receiver)
    receiver.start()
    wait_until(lambda: receiver.link_state() == "ok", what="the receiver to connect")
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
    assert "exp" not in body, "the health state carries no expiry (NS-DEVICE-ID-HEALTH)"

    wire.proxy.refuse = True
    conn = wire.proxy.connections[0]
    wire.proxy.cut()
    assert conn.of("DISCONNECT") == []
    wait_until(lambda: any(v["val"]["online"] is False for v, _ in monitor.on("_device/app-1/health")))
    wait_until(lambda: surface.verdict_of(receiver, "lwt/value")[0] == "node_silent", timeout=3,
               what="the receiver to read the node dead at once")
    assert surface.verdict_of(receiver, "lwt/value") == ("node_silent", "death-notice")
    assert receiver.link_state() == "ok", "the receiver's own link was cut: the will showed nothing"

    wire.proxy.refuse = False
    control = wire.client("bad-will", will_override={"type": "heartbeat"})
    with pytest.raises(ValueError):
        control.start()


def run_nothing_after_stop(rig):
    """After a stop nothing is sent: a publish then is refused and is not sent at the next start;
    a stop with the link down drops what is held and counts each one in `send_dropped_down`."""
    c, t, k = rig.started("stop-1")
    c.stop()
    before = c.counters()
    assert not surface.accepted(c.publish_state("st/late", 1))
    assert c.counters()["send_dropped_down"] - before["send_dropped_down"] == 1
    c.start()
    k.advance(0)
    assert not t.named("st/late")

    d, dt, dk = rig.started("stop-2")
    dt.refuse_all = True
    dt.set_link(False)
    for i in range(3):
        d.publish_state(f"st/held{i}", i)
    before = d.counters()
    d.stop()
    assert d.counters()["send_dropped_down"] - before["send_dropped_down"] == 3
    assert not [s for s in dt.sent if s.env["ns"].startswith("st/held")]


def wire_stop_from_a_handler(wire):
    """A handler may stop its own client: the stop runs off the network loop and is prompt."""
    import time
    c = wire.started("stop-3")
    took = []

    def handler(message):
        started = time.monotonic()
        c.stop()
        took.append(time.monotonic() - started)

    c.subscribe("st/x", handler)
    time.sleep(0.3)
    wire.peer().publish("st/x", state("st/x", 1, src="other"))
    wait_until(lambda: took, timeout=15, what="the stop from the handler")
    assert took[0] < 2.0, f"a stop from a handler took {took[0]:.1f} s"
    assert c.link_state() == "stopped"


def test_scen_bcc_clean_stop(wire, rig):
    run_nothing_after_stop(rig)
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
    wire.proxy.refuse = False
    wire_stop_from_a_handler(wire)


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


def test_scen_bcc_held_queue__unwritable_frame_on_the_wire(wire, monkeypatch):
    """On MQTT, a frame paho cannot write (an expiry wider than its 4 bytes, planted past the
    door) is refused at the publish, and dropped and counted at the flush of the held queue: the
    network loop never sees the error, so the link comes back once and stays up."""
    import time
    from .test_publish import plant_expiry_past_the_door
    plant_expiry_past_the_door(monkeypatch, 7777)
    c = wire.started("guard-2")
    c.declare_interval("gw/big", 7777)
    before = c.counters()
    assert not surface.accepted(c.publish_state("gw/big", 1))
    assert surface.accepted(c.publish_state("gw/ok", 1))
    wait_until(lambda: wire.proxy.publishes("gw/ok"), what="gw/ok")
    wire.proxy.cut()
    wait_until(lambda: c.link_state() == "down", what="the link down")
    assert surface.accepted(c.publish_state("gw/big", 2))      # held
    assert surface.accepted(c.publish_state("gw/after", 3))    # held behind it
    wait_until(lambda: wire.proxy.publishes("gw/after"), what="the flush")
    time.sleep(3)
    after = c.counters()
    assert c.link_state() == "ok"
    assert after["connects"] - before["connects"] == 1
    assert after["send_refused_type"] - before["send_refused_type"] == 1
    assert after["send_dropped_down"] - before["send_dropped_down"] == 1
    assert not wire.proxy.publishes("gw/big")
