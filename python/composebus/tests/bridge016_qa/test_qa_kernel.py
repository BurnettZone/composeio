"""Regression tests from an independent review of the composebus 0.1.6 kernel.
They were written from the specs, not from the kernel's own tests, and are not
locked. Each test names the requirement it attacks. Each safety test was shown
to fail when the matching fault is planted in the kernel.
"""

import os
import threading

os.environ["COMPOSEIO_OVERLAY_ENV"] = "none"

import pytest

import composebus
from composebus.bus import ComposeIOBus
from composebus.transport import BusMessage, MessageType, Transport
from composebus.transport_local import LocalTransport

STATE = MessageType.STATE
EVENT = MessageType.EVENT
NAME = "throttle/left"


def test_imports_the_build_under_test():
    """Guard against another composebus shadowing the build under test. The
    original check read a worktree path; CI installs this tree's composebus into a venv,
    so the guard here is the version the tree declares."""
    import pathlib
    import re
    toml = pathlib.Path(__file__).resolve().parents[2] / "pyproject.toml"
    declared = re.search(r'^version = "([^"]+)"', toml.read_text(), re.M).group(1)
    assert composebus.__version__ == declared, (composebus.__file__, declared)


class Stub(Transport):
    kind = "stub"

    def __init__(self, transport_id=None):
        super().__init__(transport_id=transport_id)
        self.subs = []
        self.sent = []
        self.attached_to = []

    def send(self, m):
        self.sent.append(m)

    def subscribe(self, ns, cb):
        pass

    def subscribe_all(self, cb):
        self.subs.append(cb)

    def unsubscribe(self, ns, cb):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    @property
    def is_connected(self):
        return True

    def deliver(self, m):
        for cb in list(self.subs):
            cb(m)


class Duck:
    """A connector that is NOT a composebus Transport (like WSPeer)."""

    kind = "duck"

    def __init__(self):
        self.subs = []

    def send(self, m):
        pass

    def subscribe(self, ns, cb):
        pass

    def subscribe_all(self, cb):
        self.subs.append(cb)

    def unsubscribe(self, ns, cb):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    is_connected = True

    def deliver(self, m):
        for cb in list(self.subs):
            cb(m)


@pytest.fixture
def buses():
    made = []

    def make(**kw):
        b = ComposeIOBus(**kw)
        made.append(b)
        return b

    yield make
    for b in made:
        try:
            b.stop()
        except Exception:
            pass


def monitor(bus):
    seen = []
    bus.on_message(seen.append)
    return seen


def msg(value=1, source="fx-node", **kw):
    return BusMessage(namespace=NAME, type=STATE, value=value, source=source, **kw)


# --------------------------------------------------------------------------
# REQ-BUS-ARRIVAL-STAMP: every connector, every attach path
# --------------------------------------------------------------------------

ATTACH_PATHS = [
    "attach_global_before_start",
    "attach_remote_before_start",
    "attach_local_before_start",
    "setter_global_before_start",
    "setter_remote_before_start",
    "ctor_global",
    "ctor_remote",
    "attach_global_after_start",
    "attach_remote_after_start",
    "attach_local_after_start",
    "setter_global_after_start",
    "setter_remote_after_start",
    "setter_local_after_start",
    "restart",
]


@pytest.mark.parametrize("path", ATTACH_PATHS)
def test_stamp_on_every_attach_path(buses, path):
    """[REQ-BUS-ARRIVAL-STAMP]: whatever path attached the connector, a
    delivered message reaches the monitor stamped, on a copy."""
    t = Stub(transport_id="edge")
    kw = {}
    if path == "ctor_global":
        kw["global_transport"] = t
    if path == "ctor_remote":
        kw["remote_transport"] = t
    bus = buses(bus_id="b", **kw)
    seen = monitor(bus)
    before = path.endswith("before_start")
    if before:
        if path.startswith("attach_"):
            bus.attach_connector(t, path.split("_")[1])
        else:
            setattr(bus, "_" + path.split("_")[1], t)
    bus.start(announce_time=False)
    if path.endswith("after_start"):
        if path.startswith("attach_"):
            bus.attach_connector(t, path.split("_")[1])
        else:
            setattr(bus, "_" + path.split("_")[1], t)
    if path == "restart":
        bus.attach_connector(t, "global")
        bus.stop()
        bus.start(announce_time=False)
    assert "edge" in bus.attachments().transports, path
    original = msg()
    t.deliver(original)
    got = [m for m in seen if m.source == "fx-node"]
    assert len(got) == 1, (path, got)
    assert got[0].arrived_via == "edge", path
    assert got[0] is not original, "stamped the sender's object"
    assert original.arrived_via == "", "sender's object written"


def test_stamp_on_a_duck_typed_connector_late(buses):
    """A non-Transport connector (WSPeer's shape) attached late is stamped
    with its kind, and allows nothing."""
    bus = buses(bus_id="b")
    seen = monitor(bus)
    bus.start(announce_time=False)
    d = Duck()
    bus.attach_connector(d, "global")
    d.deliver(msg())
    got = [m for m in seen if m.source == "fx-node"]
    assert [m.arrived_via for m in got] == ["duck"]
    assert bus.attachments().transports["duck"](NAME) is False


def test_stamp_on_a_shared_global_inproc(buses):
    """A LocalTransport shared as a GLOBAL connector between two buses: Y's
    monitor sees a stamped copy; X's own message object is not written."""
    shared = LocalTransport(transport_id="lnk")
    x = buses(bus_id="X")
    y = buses(bus_id="Y")
    x.attach_connector(shared, "global")
    y.attach_connector(shared, "global")
    xs, ys = monitor(x), monitor(y)
    x.start(announce_time=False)
    y.start(announce_time=False)
    m = msg(source="x-mod")
    x.send_message(m)
    yg = [mm for mm in ys if mm.source == "x-mod"]
    assert [mm.arrived_via for mm in yg] == ["lnk"]
    xg = [mm for mm in xs if mm.source == "x-mod"]
    assert [mm.arrived_via for mm in xg] == [""]
    assert m.arrived_via == ""


def test_stamp_copy_shares_no_writable_state_with_sender_flags(buses):
    """[REQ-BUS-ARRIVAL-STAMP] st.5: the delivering side keeps its object
    untouched even when it set via_gateway and a detail."""
    t = Stub(transport_id="edge")
    bus = buses(bus_id="b")
    bus.attach_connector(t, "global")
    seen = monitor(bus)
    bus.start(announce_time=False)
    original = msg(arrived_via="spoof:7", via_gateway=True)
    t.deliver(original)
    got = [m for m in seen if m.source == "fx-node"][0]
    assert got.arrived_via == "edge:7"
    assert got.via_gateway is True
    assert original.arrived_via == "spoof:7"
    assert original.loopback_token is None


# --------------------------------------------------------------------------
# Loopback token: identity, never content
# --------------------------------------------------------------------------

class EqualsEverything:
    def __eq__(self, other):
        return True

    def __hash__(self):
        return 0


def test_loopback_token_compared_by_identity_not_equality(buses):
    """A message on a local connector whose token == everything but is not
    this bus's token is an ENTRY: stamped and dispatched."""
    shared = LocalTransport()
    x = buses(bus_id="X", local_transport=shared)
    seen = monitor(x)
    x.start(announce_time=False)
    m = msg(source="other")
    m.loopback_token = EqualsEverything()
    shared.send(m)
    got = [mm for mm in seen if mm.source == "other"]
    assert [mm.arrived_via for mm in got] == ["inproc"]
    assert got[0].loopback_token is None


def test_loopback_token_of_another_bus_is_an_entry(buses):
    shared = LocalTransport()
    x = buses(bus_id="X", local_transport=shared)
    y = buses(bus_id="Y")
    seen = monitor(x)
    x.start(announce_time=False)
    m = msg(source="other")
    m.loopback_token = y._loopback_token
    shared.send(m)
    assert [mm.arrived_via for mm in seen if mm.source == "other"] == ["inproc"]


def test_loopback_token_not_serialised():
    m = msg()
    m.loopback_token = object()
    m.publish_ordinal = 5
    d = m.to_json()
    assert "loopback_token" not in d and "publish_ordinal" not in d
    d["loopback_token"] = "x"
    d["publish_ordinal"] = 9
    d["arrived_via"] = "can:1"
    d["via_gateway"] = True
    back = BusMessage.from_json(d)
    assert back.loopback_token is None and back.publish_ordinal is None
    assert back.arrived_via == "" and back.via_gateway is False


def test_own_publish_not_redispatched_on_any_local_connector(buses):
    """Two local connectors (private + shared): own publish dispatched once."""
    shared = LocalTransport(transport_id="sh")
    x = buses(bus_id="X")
    x.attach_connector(shared, "local")
    seen = monitor(x)
    vals = []
    x.subscribe(NAME, lambda n, new, old: vals.append(new))
    x.start(announce_time=False)
    x.publish_state(NAME, 7, source="me")
    assert len([m for m in seen if m.source == "me"]) == 1
    assert vals == [7]


# --------------------------------------------------------------------------
# A local publish must not write the publisher's object in a way that changes
# what ANOTHER bus's walk sees (the C1 hole by a shared object).
# --------------------------------------------------------------------------

def test_relay_of_a_stamped_object_does_not_unstamp_it_for_later_callbacks(buses):
    """X receives a message through connector 'edge' (stamped copy). An
    on_message callback on X (a naive relay) publishes that same object on bus
    Y with send_message. A later callback on X (a guard) must still see
    arrived_via 'edge'. If Y's local publish clears arrived_via in place, the
    guard sees a native-looking message."""
    t = Stub(transport_id="edge")
    x = buses(bus_id="X")
    y = buses(bus_id="Y")
    x.attach_connector(t, "global")
    x.start(announce_time=False)
    y.start(announce_time=False)
    guard_saw = []
    x.on_message(lambda m: y.send_message(m) if m.source == "fx-node" else None)
    x.on_message(lambda m: guard_saw.append(m.arrived_via) if m.source == "fx-node" else None)
    t.deliver(msg())
    assert guard_saw == ["edge"], guard_saw


# --------------------------------------------------------------------------
# Base Transport.allows, registry entries
# --------------------------------------------------------------------------

def test_base_allows_false_for_every_name_and_peer():
    s = Stub()
    for n in (NAME, "*", "", "anything/at/all"):
        assert s.allows(n) is False
        assert s.allows(n, peer_id="p") is False
    assert Transport.allows(s, NAME) is False
    assert s.has_session("p") is True


def test_registry_entry_is_the_transports_own_allows_live(buses):
    """[REQ-TRANSPORT-ACTUATION-ALLOW] via registry: a replaced table is read
    at once through an OLD snapshot too (the snapshot holds the bound
    method, not a copy of the table)."""
    lt = LocalTransport(transport_id="lt", actuation_allow=[NAME])
    bus = buses(bus_id="b")
    bus.attach_connector(lt, "global")
    snap = bus.attachments()
    assert snap.transports["lt"](NAME) is True
    lt.set_actuation_allow([])
    assert snap.transports["lt"](NAME) is False


# --------------------------------------------------------------------------
# Copy-on-write registry
# --------------------------------------------------------------------------

def test_snapshot_immutable(buses):
    bus = buses(bus_id="b")
    bus.attach_connector(Stub(transport_id="a"), "global")
    bus.attach_bridge("br1", lambda n: True)
    bus.mark_protected("p")
    s = bus.attachments()
    with pytest.raises(TypeError):
        s.transports["zz"] = lambda n, peer_id=None: True
    with pytest.raises(TypeError):
        s.bridges["zz"] = lambda n: True
    with pytest.raises(Exception):
        s.protected = frozenset({"x"})
    with pytest.raises(AttributeError):
        s.protected.add("x")
    bus.attach_connector(Stub(transport_id="b2"), "global")
    bus.detach_bridge("br1")
    bus.mark_protected("q")
    assert set(s.transports) == {"a"}
    assert set(s.bridges) == {"br1"}
    assert s.protected == frozenset({"p"})
    assert bus.attachments() is not s


def test_failed_attach_leaves_snapshot_identical(buses):
    bus = buses(bus_id="b")
    bus.attach_connector(Stub(transport_id="a"), "global")
    s = bus.attachments()
    with pytest.raises(ValueError):
        bus.attach_connector(Stub(transport_id="a"), "remote")
    with pytest.raises(ValueError):
        bus.attach_bridge("x:y", lambda n: True)
    bus.attach_bridge("ok", lambda n: True)
    s2 = bus.attachments()
    with pytest.raises(ValueError):
        bus.attach_bridge("ok", lambda n: False)
    assert bus.attachments() is s2
    assert bus.connectors("remote") == []


def test_setter_replacement_removes_old(buses):
    bus = buses(bus_id="b")
    a, b = Stub(transport_id="a"), Stub(transport_id="b")
    bus._global = a
    assert set(bus.attachments().transports) == {"a"}
    bus._global = b
    assert set(bus.attachments().transports) == {"b"}
    bus._global = None
    assert set(bus.attachments().transports) == set()


def test_setter_duplicate_id_refused(buses):
    bus = buses(bus_id="b")
    bus._global = Stub(transport_id="a")
    with pytest.raises(ValueError):
        bus._remote = Stub(transport_id="a")
    assert bus._remote is None


def test_setter_colon_from_subclass_refused(buses):
    class Odd(Stub):
        @property
        def transport_id(self):
            return "x:y"

    bus = buses(bus_id="b")
    with pytest.raises(ValueError):
        bus._remote = Odd()
    with pytest.raises(ValueError):
        bus._local = Odd()
    with pytest.raises(ValueError):
        ComposeIOBus(bus_id="c", global_transport=Odd())


def test_concurrent_writers_lose_nothing(buses):
    bus = buses(bus_id="b")
    N = 200
    barrier = threading.Barrier(4)

    def bridges(off):
        barrier.wait()
        for i in range(N):
            bus.attach_bridge(f"b{off}-{i}", lambda n: True)

    def protect():
        barrier.wait()
        for i in range(N):
            bus.mark_protected(f"p/{i}")

    def conns():
        barrier.wait()
        for i in range(N):
            bus.attach_connector(Stub(transport_id=f"t{i}"), "global")

    th = [threading.Thread(target=bridges, args=(0,)),
          threading.Thread(target=bridges, args=(1,)),
          threading.Thread(target=protect), threading.Thread(target=conns)]
    for t in th:
        t.start()
    for t in th:
        t.join()
    s = bus.attachments()
    assert len(s.bridges) == 2 * N
    assert len(s.protected) == N
    assert len(s.transports) == N


def test_on_attach_after_snapshot_and_exception_does_not_undo(buses, caplog):
    class Boom(Stub):
        def on_attach(self, bus):
            self.saw = set(bus.attachments().transports)
            raise RuntimeError("boom")

    bus = buses(bus_id="b")
    t = Boom(transport_id="boom")
    with caplog.at_level("ERROR"):
        bus.attach_connector(t, "global")
    assert t.saw == {"boom"}
    assert "boom" in bus.attachments().transports
    assert any("boom" in r.getMessage() for r in caplog.records)


def test_on_attach_once_per_registration_on_every_path(buses):
    class Count(Stub):
        def __init__(self, tid):
            super().__init__(tid)
            self.n = 0

        def on_attach(self, bus):
            self.n += 1

    lt = LocalTransport(transport_id="lt")
    calls = []
    lt.on_attach = lambda bus: calls.append(bus)  # instance override
    bus = buses(bus_id="b", local_transport=lt)
    assert len(calls) == 1
    c1, c2, c3 = Count("c1"), Count("c2"), Count("c3")
    bus._global = c1
    bus._remote = c2
    bus.attach_connector(c3, "global")
    bus.attach_connector(Stub(transport_id="zz"), "global")  # rebuild
    assert (c1.n, c2.n, c3.n) == (1, 1, 1)
    assert len(calls) == 1


# --------------------------------------------------------------------------
# Callback walk
# --------------------------------------------------------------------------

def test_callback_walk_copy_on_incoming_dispatch(buses):
    """[REQ-BUS-MESSAGE-CALLBACK-WALK] on the INCOMING path (l.660), which the
    locked scenario exercises only on a local publish."""
    t = Stub(transport_id="edge")
    bus = buses(bus_id="b")
    bus.attach_connector(t, "global")
    g_seen, n_seen = [], []

    def n(m):
        n_seen.append(m.value)

    def b(m):
        bus.off_message(b)
        bus.on_message(n)

    bus.on_message(b)
    bus.on_message(lambda m: g_seen.append(m.value))
    bus.start(announce_time=False)
    t.deliver(msg(value=1))
    t.deliver(msg(value=2))
    assert g_seen == [1, 2]
    assert n_seen == [2]


# --------------------------------------------------------------------------
# forward
# --------------------------------------------------------------------------

def test_forward_does_not_write_callers_object_and_assigns_no_seq(buses):
    bus = buses(bus_id="b")
    bus.start(announce_time=False)
    seen = monitor(bus)
    m = BusMessage(namespace="far", type=STATE, value=3, source="app",
                   sequence=6, gw="h", ttl_ms=200, arrived_via="can:7",
                   via_gateway=True, data={"relayed": True, "k": 1})
    bus.forward(m, "x")
    out = [mm for mm in seen if mm.namespace == "x"][0]
    assert out is not m
    assert (out.source, out.sequence, out.gw, out.ttl_ms) == ("app", 6, "h", 200)
    assert out.arrived_via == "" and out.via_gateway is False
    assert "relayed" not in out.data and out.data.get("k") == 1
    assert m.namespace == "far" and m.arrived_via == "can:7"
    assert m.data == {"relayed": True, "k": 1}
    assert m.via_gateway is True


def test_forward_does_not_stamp_ttl_on_expiring_command(buses):
    bus = buses(bus_id="b")
    bus.declare_command("cmd/go", expiry_s=1)
    seen = monitor(bus)
    bus.forward(BusMessage(namespace="cmd/go", type=STATE, value=1, source="a"),
                "cmd/go")
    assert [m.ttl_ms for m in seen if m.namespace == "cmd/go"] == [None]


# --------------------------------------------------------------------------
# seq
# --------------------------------------------------------------------------

def test_seq_unique_under_threads(buses):
    bus = buses(bus_id="b")
    seen = monitor(bus)
    bus.register_namespace("ev/t", "json")

    def run():
        for _ in range(500):
            bus.publish_event("ev/t", "e", {}, source="s")

    th = [threading.Thread(target=run) for _ in range(6)]
    for t in th:
        t.start()
    for t in th:
        t.join()
    seqs = sorted(m.sequence for m in seen if m.namespace == "ev/t")
    assert seqs == list(range(1, 3001))


def test_seq_is_32_bit(buses):
    bus = buses(bus_id="b")
    seen = monitor(bus)
    bus.register_namespace("ev/w", "json")
    bus._seq_counters[("s", "ev/w")] = 70000
    bus.publish_event("ev/w", "e", {}, source="s")
    assert [m.sequence for m in seen if m.namespace == "ev/w"] == [70001]


def test_seq_wrap_never_emits_zero(buses):
    """A kernel seq of 0 means 'no sequence' to every receiver
    (REQ-SEQ-RECEIVER-CHECK). At the 32-bit wrap the kernel must not emit 0
    (or the receiver reads an unchecked message, then a 'restart')."""
    bus = buses(bus_id="b")
    seen = monitor(bus)
    bus.register_namespace("ev/w", "json")
    bus._seq_counters[("s", "ev/w")] = (1 << 32) - 1
    bus.publish_event("ev/w", "e", {}, source="s")
    assert [m.sequence for m in seen if m.namespace == "ev/w"] != [0]


# --------------------------------------------------------------------------
# present_at late count
# --------------------------------------------------------------------------

def test_late_count_cap_and_evicted(buses):
    t = Stub(transport_id="edge")
    bus = buses(bus_id="b")
    bus.attach_connector(t, "global")
    bus.start(announce_time=False)
    now = bus.bus_time()
    for i in range(1030):
        t.deliver(BusMessage(namespace=f"n/{i}", type=STATE, value=1,
                             source="s", present_at=now - 5))
    assert len(bus.late_present_at) == 1024
    assert bus.late_present_at_evicted == 6
    with pytest.raises(TypeError):
        bus.late_present_at[("a", "b")] = (1, 1.0)


def test_late_is_measured_on_a_bus_with_a_time_master(buses):
    """REQ-PRESENT-AT-LATE on a bus that runs the default time plugin (so a
    `_bus/time` tick, WHOLE seconds, has been seen). A message 0.3 s late by
    the bus's own clock source must be counted with lateness ~0.3 s."""
    import time as _t
    t = Stub(transport_id="edge")
    bus = buses(bus_id="b")
    bus.attach_connector(t, "global")
    bus.start()  # announce_time=True: publishes a whole-second tick
    wall = _t.time()
    t.deliver(BusMessage(namespace=NAME, type=STATE, value=1, source="fx",
                         present_at=wall - 0.3))
    entry = bus.late_present_at.get(("fx", NAME))
    assert entry is not None, ("not counted late", bus.bus_time() - wall)
    assert abs(entry[1] - 0.3) < 0.05, entry


def test_bus_time_monotone_across_first_tick(buses):
    """[REQ-PRESENT-AT-LATE]: bus_time is the host's wall clock, kept monotone.
    It must not jump backwards when the first tick is seen."""
    bus = buses(bus_id="b")
    before = bus.bus_time()
    bus.start()  # publishes the first tick, int(wall)
    after = bus.bus_time()
    assert after >= before, (before, after)


def test_mark_protected_is_copy_on_write_against_the_current_snapshot(buses):
    bus = buses(bus_id="b")
    bus.mark_protected("p")
    s = bus.attachments()
    bus.mark_protected("q")
    assert s.protected == frozenset({"p"})
    assert bus.attachments().protected == frozenset({"p", "q"})
    s2 = bus.attachments()
    bus.attach_bridge("br", lambda n: True)
    assert len(s2.bridges) == 0


def test_late_count_and_lateness_shape_k4(buses):
    """REQ-PRESENT-AT-LATE with its count and last-lateness shape, which the locked test could not
    read: count rises by 1 per late arrival, last lateness ~0.3 s; an early
    one and one without present_at are not counted."""
    t = Stub(transport_id="edge")
    bus = buses(bus_id="b")
    bus.attach_connector(t, "global")
    bus.start(announce_time=False)
    for _ in range(2):
        t.deliver(msg(source="fx", present_at=bus.bus_time() - 0.3))
    t.deliver(msg(source="fx", present_at=bus.bus_time() + 5))
    t.deliver(msg(source="fx"))
    count, last = bus.late_present_at[("fx", NAME)]
    assert count == 2 and abs(last - 0.3) < 0.05
