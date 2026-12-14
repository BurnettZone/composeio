"""A command is never replayed: the rule lives where ALL traffic passes, not where some does.

[SPEC:CXC-COMPOSEBUS-KERNEL] [CXC-CBK-COMMAND-NAMESPACE].

Two choke points carry the rule, whichever transport or bridge is attached:

  OUTBOUND  `ComposeIOBus._send_message`: every message of a command namespace leaves
            with `retain = False`, to the local, the global and the remote connector alike
            (and the pre-built-envelope seam `send_message`).
  INBOUND   the bus's own dispatch of what a transport hands it: a STATE delivery flagged
            `retained` on a command namespace is dropped and counted, whatever the
            transport is. These tests use a transport that is NOT the MQTT transport, so a
            drop moved back into one transport turns them red.

A REPLAY PATH THAT HAS NO `retained` FLAG (CAN has none; a peer hub's hello index and the
WebSocket replay are built from the namespace's current value) cannot be caught by the
inbound drop. Each of those is told, or asks, once: the bus tells every transport that a
namespace became a command (`Transport.do_not_retain`), and the two replays that are not
transports ask `Namespace.command`. One test per path, each with its control: an ordinary
STATE namespace is still replayed.

The repository scan, by namespace, lives in test_command_namespace_scan.py.
"""
from __future__ import annotations

import pytest

from composebus.bus import ComposeIOBus
from composebus.namespace import Scope
from composebus.transport import BusMessage, MessageType, Transport

CMD = "unit/job/submit"
STATE_NS = "unit/job/status"


class _Rec(Transport):
    """A transport that is not MQTT: records what the bus sends, and can hand the bus a message."""

    def __init__(self, transport_id: str | None = None):
        super().__init__(transport_id=transport_id)  # composebus 0.1.6 REQ-TRANSPORT-ID: a transport_id is unique per bus.
        self.sent: list[BusMessage] = []
        self.alls: list = []

    def send(self, m):
        self.sent.append(m)

    def subscribe(self, ns, cb):
        pass

    def subscribe_all(self, cb):
        self.alls.append(cb)

    def unsubscribe(self, ns, cb):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    @property
    def is_connected(self):
        return True

    def deliver(self, ns, value, *, retained):
        m = BusMessage(namespace=ns, type=MessageType.STATE, value=value,
                       source="far", scope="global")
        m.retained = retained
        for cb in self.alls:
            cb(m)


# --------------------------------------------------------------------------- #
# OUTBOUND: one place stamps retain=False, for every connector class.
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("scope", [Scope.LOCAL, Scope.GLOBAL, Scope.REMOTE])
def test_every_connector_class_is_handed_a_command_unretained(scope):
    loc, glob, rem = _Rec("loc"), _Rec("glob"), _Rec("rem")
    bus = ComposeIOBus("out", local_transport=loc, global_transport=glob,
                       remote_transport=rem)
    bus.register_namespace(CMD, "json", scope=scope)
    bus.register_namespace(STATE_NS, "json", scope=scope)
    bus.declare_command(CMD)
    bus.publish_state(CMD, {"job_id": "J1"}, source="t")
    bus.publish_state(STATE_NS, {"s": 1}, source="t")
    seen = [m for t in (loc, glob, rem) for m in t.sent]
    cmds = [m for m in seen if m.namespace == CMD]
    assert cmds, "no connector was handed the command (the instrument is blind)"
    assert all(m.retain is False for m in cmds)
    # control: an ordinary STATE is still handed over as retainable
    assert [m.retain for m in seen if m.namespace == STATE_NS]
    assert all(m.retain is True for m in seen if m.namespace == STATE_NS)


def test_a_pre_built_envelope_sent_through_the_kernel_seam_is_unretained_too():
    glob = _Rec()
    bus = ComposeIOBus("seam", global_transport=glob)
    bus.register_namespace(CMD, "json", scope=Scope.GLOBAL)
    bus.declare_command(CMD)
    bus.send_message(BusMessage(namespace=CMD, type=MessageType.STATE, value=1,
                                source="t", scope="global", retain=True))
    assert [m.retain for m in glob.sent if m.namespace == CMD] == [False]


# --------------------------------------------------------------------------- #
# INBOUND: one place drops a retained copy, whatever transport delivered it.
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("which", ["global", "remote"])
def test_a_retained_command_from_any_external_transport_is_dropped_and_counted(which):
    t = _Rec()
    bus = ComposeIOBus("in", **{f"{which}_transport": t})
    got = []
    bus.register_namespace(CMD, "json", scope=Scope.GLOBAL)
    bus.declare_command(CMD)
    bus.subscribe(CMD, lambda ns, v, old=None: got.append(v))
    bus.subscribe_pattern("unit/*", lambda ns, v, old=None: got.append(("pat", ns)))
    bus.start(announce_time=False)
    t.deliver(CMD, {"job_id": "J1"}, retained=True)
    assert got == [], "a retained command reached a subscriber"
    assert bus.get_namespace(CMD).retained_dropped == 1
    # control: the same message live is acted on
    t.deliver(CMD, {"job_id": "J2"}, retained=False)
    assert {"job_id": "J2"} in got


# --------------------------------------------------------------------------- #
# REPLAY PATHS WITH NO retained FLAG.
# --------------------------------------------------------------------------- #
def _can_rig(*, declare_first: bool):
    from composeio.peer import CanBridge, CanIdRegistry, MockCanBus, MockCanNode
    bus = ComposeIOBus(bus_id="can-edge")
    reg = CanIdRegistry()
    reg.register_prefix("jumpdrive", block_bits=4)
    for ns in ("jumpdrive/arm", "jumpdrive/status"):
        bus.register_namespace(ns, "json")
        reg.register(ns)
    if declare_first:
        bus.declare_command("jumpdrive/arm")
    can = MockCanBus()
    bridge = CanBridge(reg, can, subscriptions=["jumpdrive/*"])
    bus._global = bridge
    bus.start()
    ids: list[int] = []
    late = MockCanNode("late-joiner", on_receive=lambda cid, data: ids.append(cid))
    late.set_filters([reg.prefix_to_mask("jumpdrive/*")])
    can.attach(late)
    return bus, reg, can, bridge, ids


def test_can_bridge_does_not_replay_a_command_to_a_late_joiner():
    bus, reg, _can, bridge, ids = _can_rig(declare_first=True)
    try:
        bus.publish_state("jumpdrive/arm", {"go": 1}, source="p")
        bus.publish_state("jumpdrive/status", "ok", source="p")
        ids.clear()                                  # only what the late joiner is handed
        bridge.rebroadcast_retained()
        assert reg.namespace_to_id("jumpdrive/status") in ids      # control: state replays
        assert reg.namespace_to_id("jumpdrive/arm") not in ids, "CAN replayed a command"
        assert bridge.last_state("jumpdrive/arm") is None
    finally:
        bus.stop()


def test_can_bridge_forgets_a_command_declared_after_it_was_published():
    bus, reg, _can, bridge, ids = _can_rig(declare_first=False)
    try:
        bus.publish_state("jumpdrive/arm", {"go": 1}, source="p")
        assert bridge.last_state("jumpdrive/arm") == {"go": 1}      # premise: it was kept
        bus.declare_command("jumpdrive/arm")
        ids.clear()
        bridge.rebroadcast_retained()
        assert reg.namespace_to_id("jumpdrive/arm") not in ids
        assert bridge.last_state("jumpdrive/arm") is None
    finally:
        bus.stop()


def test_can_bridge_does_not_keep_an_inbound_command_for_replay():
    from composeio.peer import MockCanNode, fragment
    import json
    bus, reg, can, bridge, ids = _can_rig(declare_first=True)
    try:
        inj = MockCanNode("injector", on_receive=lambda c, d: None)
        can.attach(inj)
        for ns, val in (("jumpdrive/arm", "go"), ("jumpdrive/status", "ok")):
            cid = reg.namespace_to_id(ns)
            for fr in fragment(json.dumps(val).encode(), 8):
                can.send(cid, fr, sender=inj)
        assert bridge.last_state("jumpdrive/status") == "ok"        # control
        assert bridge.last_state("jumpdrive/arm") is None
    finally:
        bus.stop()


def test_websocket_replay_says_it_is_a_replay_and_the_receiving_bus_drops_it():
    """A replay that CAN carry the flag SETS it; the one dispatch drop does the rest (no closure
    in the replay itself): the frame a peer is handed is a command copy marked `retained`, and a
    Python bus that declared the namespace never lets a subscriber act on it."""
    from composeio.connector_replay import replay_retained
    src = ComposeIOBus("ws")
    for ns in ("_app/doc/open", "_app/doc/state"):
        src.register_namespace(ns, "json", scope=Scope.GLOBAL)
    src.declare_command("_app/doc/open")
    src.publish_state("_app/doc/open", {"path": "x"}, source="t")
    src.publish_state("_app/doc/state", {"open": True}, source="t")
    out: list[dict] = []
    replay_retained(src, ["_app/*"], out.append)
    by_ns = {w["ns"]: w for w in out}
    assert set(by_ns) == {"_app/doc/open", "_app/doc/state"}, "the replay left out a namespace"
    assert all(w["retained"] is True for w in out), "a replayed frame is not marked retained"

    # the receiving side: wire dict -> BusMessage -> the bus's own dispatch
    for declared in (True, False):
        t = _Rec()
        rx = ComposeIOBus(f"rx-{declared}", global_transport=t)
        got: list = []
        rx.register_namespace("_app/doc/open", "json", scope=Scope.GLOBAL)
        if declared:
            rx.declare_command("_app/doc/open")
        rx.subscribe("_app/doc/open", lambda ns, v, old=None, got=got: got.append(v))
        rx.start(announce_time=False)
        for cb in t.alls:
            cb(BusMessage.from_json(by_ns["_app/doc/open"]))
        if declared:
            assert got == [], "a replayed command reached a subscriber of a declaring bus"
            assert rx.get_namespace("_app/doc/open").retained_dropped == 1
        else:
            assert got == [{"path": "x"}], "control: an undeclared receiver is handed the copy"


def test_the_wire_envelope_carries_the_retained_flag_in_and_out_of_json():
    m = BusMessage(namespace="a/b", type=MessageType.STATE, value=1, source="s", scope="global")
    assert "retained" not in m.to_json(), "a live message must not grow a retained key"
    back = BusMessage.from_json({**m.to_json(), "retained": True})
    assert back.retained is True
    assert BusMessage.from_json(m.to_json()).retained is False


def test_the_can_wire_has_no_free_bit_for_a_retained_flag_so_the_closure_stays():
    """CAN's 8 data bytes are ISO-TP framed and the 29-bit arbitration id is fully assigned
    (ack flag, namespace slot, correlation id). If a bit is ever freed this test says so: use
    it for the flag and remove the CanBridge closure."""
    from composeio.peer import canmap
    assigned = canmap.ACK_FLAG | canmap.SLOT_FIELD_MASK | canmap.CID_MASK
    assert assigned == canmap.CAN_EXT_MASK, "a CAN id bit is free: carry `retained` in it"
    assert (canmap.ACK_FLAG & canmap.SLOT_FIELD_MASK) == 0 and (canmap.SLOT_FIELD_MASK & canmap.CID_MASK) == 0


def test_peer_hub_hello_index_skips_a_command():
    from composeio.peer import PeerHub
    bus = ComposeIOBus("hub")
    for ns in ("a/cmd", "a/state"):
        bus.register_namespace(ns, "json", scope=Scope.GLOBAL)
    bus.declare_command("a/cmd")
    bus.publish_state("a/cmd", 1, source="t")
    bus.publish_state("a/state", 2, source="t")
    hub = PeerHub()
    bus.attach_connector(hub)      # the index holds only what the bus would send the hub
    index = hub._scoped_index(["a/*"])
    assert index.get("a/state") == 2                                 # control
    assert "a/cmd" not in index


def test_the_hello_index_does_not_leak_a_command_into_the_edge_mirror_over_a_real_session():
    """The index is a snapshot dict with no per-entry flag, so the hub closes it where it is built;
    this is the REAL hub and link over loopback, and the edge mirror is what a reader asks."""
    import time
    from composeio.peer import PeerHub, PeerLink
    master = ComposeIOBus(bus_id="master")
    hub = PeerHub(auth_token="T")
    master._global = hub
    hub.bind_bus(master)
    for ns in ("a/cmd", "a/state"):
        master.register_namespace(ns, "json", scope=Scope.GLOBAL)
    master.declare_command("a/cmd")
    master.start()
    master.publish_state("a/cmd", {"go": 1}, source="t")
    master.publish_state("a/state", {"ok": 1}, source="t")
    edge = ComposeIOBus(bus_id="edge")
    link = PeerLink(host="127.0.0.1", port=hub.port, subscriptions=["a/*"], auth_token="T",
                    connect_timeout=2.0, auto_reconnect=False)
    edge._global = link
    edge.start()
    try:
        end = time.monotonic() + 5
        while time.monotonic() < end and link.mirror.get("a/state") is None:
            time.sleep(0.05)
        assert link.mirror.get("a/state") == {"ok": 1}, "control: the state never reached the mirror"
        assert link.mirror.get("a/cmd") is None, "the edge mirror holds a command"
        assert "a/cmd" not in link.mirror.namespaces()
    finally:
        edge.stop()
        master.stop()


# --------------------------------------------------------------------------- #
# DECLARATION ORDER and the old-kernel story.
# --------------------------------------------------------------------------- #
def test_declare_command_creates_the_namespace_and_is_idempotent():
    bus = ComposeIOBus("decl")
    ns = bus.declare_command("x/y/open")
    assert ns.command is True and bus.get_namespace("x/y/open") is ns
    assert bus.declare_command("x/y/open") is ns
    assert bus.ensure_namespace("x/y/other").command is False        # control


def test_a_command_declaration_reaches_the_namespace_descriptor():
    bus = ComposeIOBus("desc")
    bus.declare_command("x/y/open")
    bus.ensure_namespace("x/y/state")
    assert bus.get_namespace("x/y/open").to_dict().get("command") is True
    assert "command" not in bus.get_namespace("x/y/state").to_dict()
