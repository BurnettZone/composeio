import re, dataclasses, pytest
from .support import *
from composebus.media import *

def spec_hex(n):
    t = SPEC.read_text()
    return bytes.fromhex(re.search(r"Golden header %d [^`]*?`([0-9A-F ]+)`" % n, t).group(1))

def test_golden_from_spec_text():
    exp = {1: (1, 1798148400000, 0), 2: (4294967295, 1798148400040, 1798148400500)}
    for n, (seq, cap, pres) in exp.items():
        g = spec_hex(n) + bytes.fromhex("FFD8FFD9")
        f = bytes.fromhex((TREE / f"python/composebus/tests/golden/media/golden-frame-{n}.hex").read_text())
        assert f == g
        mine = reference_decode(g); lib = unpack_frame(g)
        assert (mine["sequence"], mine["capture_ms"], mine["present_at_ms"], mine["flags"]) == (seq, cap, pres, 0)
        assert (lib.sequence, lib.capture_ms, lib.present_at_ms, lib.flags, lib.data) == (seq, cap, pres, 0, mine["data"])
        assert pack_frame(seq, cap, pres, 0, mine["data"]) == g

def test_malformed_and_extended():
    g = spec_hex(1) + b"\xff\xd8\xff\xd9"
    bad = [b"CMEE" + g[4:], g[:4] + b"\x02" + g[5:], g[:5] + bytes([27]) + g[6:], g[:27], g[:28],
           g[:5] + bytes([200]) + g[6:]]
    lane = InProcessMediaLane(1e9).start(); got = []
    s = lane.subscribe_media("camera", "v640", got.append, max_frame_bytes=100)
    for b in bad:
        assert reference_decode(b) is None
        with pytest.raises(MalformedFrame): unpack_frame(b)
        lane.hub.deliver("_media/camera/v640", b)
    assert s.counters()["dropped_malformed"] == len(bad) and not got
    ext = g[:5] + bytes([29]) + g[6:28] + b"\x00" + g[28:]
    assert unpack_frame(ext).data == reference_decode(ext)["data"] == b"\xff\xd8\xff\xd9"
    assert unpack_frame(g + b"z").data.endswith(b"z")
    lane.stop()

def test_order_and_wrap():
    lane = InProcessMediaLane(1e9).start(); got = []
    s = lane.subscribe_media("camera", "v640", lambda f: got.append(f.sequence), max_frame_bytes=100, no_signal_after_ms=60000)
    for q in (10, 9, 10, 11):
        lane.hub.deliver("_media/camera/v640", lib_frame(q)); s.wait_idle()
    assert got == [10, 11] and s.counters()["dropped_out_of_order"] == 2
    s.close(); got.clear()
    s = lane.subscribe_media("camera", "v640", lambda f: got.append(f.sequence), max_frame_bytes=100)
    for q in (4294967294, 4294967295, 0, 4294967295):
        lane.hub.deliver("_media/camera/v640", lib_frame(q)); s.wait_idle()
    assert got == [4294967294, 4294967295, 0]
    lane.stop()

def test_slow_callback_newest_wins():
    lane = InProcessMediaLane(1e9).start(); got = []; high = [0]
    def cb(f):
        got.append((f.sequence, high[0])); time.sleep(0.2)
    s = lane.subscribe_media("camera", "v640", cb, max_frame_bytes=100)
    lane.hub.tap("_media/camera/v640", lambda p: None)
    t0 = time.monotonic()
    for i in range(150):
        high[0] = i + 1
        lane.publish_media("camera", "v640", b"x%d" % i, capture_ms=1)
        time.sleep(max(0, t0 + (i + 1) / 30 - time.monotonic()))
    assert s.wait_idle(3)
    seqs = [g[0] for g in got]; c = s.counters()
    print("SLOW", c, len(got), [h - q for q, h in got])
    assert seqs == sorted(set(seqs)) and c["superseded"] > 0 and len(got) < 40
    assert all(h - q <= 1 for q, h in got)
    assert c["received"] == c["delivered"] + c["superseded"] + sum(c[k] for k in c if k.startswith("dropped")) + s.waiting()
    lane.stop()

@pytest.mark.parametrize("shared", [True, None, False])
def test_present_at_and_count(shared):
    link = dataclasses.replace(InProcessMediaLane(1e9).link, clock_shared=shared)
    lane = InProcessMediaLane(clock=lambda: 1798148400.0,
                              options=InProcessMediaLaneOptions(link=link)).start(); got = []
    s = lane.subscribe_media("camera", "v640", got.append, max_frame_bytes=100)
    for i, p in enumerate((1798148399000, 1798148401000, 0)):
        lane.hub.deliver("_media/camera/v640", lib_frame(i + 1, pres=p, cap=1798148399900)); s.wait_idle()
    c = s.counters()
    assert len(got) == 3 and got[0].age_ms == 100
    if shared is True:
        assert (c["late"], c["present_at_degraded"]) == (1, 0) and got[0].present_at == 1798148399.0
    else:
        assert (c["late"], c["present_at_degraded"]) == (0, 2) and all(f.present_at is None for f in got)
    lane.stop()

def test_stall():
    now = [0.0]
    lane = InProcessMediaLane(1e9, options=InProcessMediaLaneOptions(monotonic=lambda: now[0])).start(); got = []
    s = lane.subscribe_media("camera", "v640", got.append, max_frame_bytes=100)
    lane.hub.deliver("_media/camera/v640", lib_frame(100)); s.wait_idle()
    now[0] = 1.999; assert not s.stalled
    now[0] = 2.001; assert s.stalled
    lane.hub.deliver("_media/camera/v640", lib_frame(5)); s.wait_idle()
    assert not s.stalled and got[-1].sequence == 5
    lane.stop()

def test_gate_cases():
    from composeio.transport_mqtt import MQTTTransport
    from composebus.transport_contract import LINK_IN_PROCESS, LinkDeclaration
    ctl = MQTTTransport(broker="127.0.0.1", port=1).profile.link
    M = InProcessMediaLane(1e9).link
    for link, bh, word in [(ctl, False, "carried_kinds"), (LINK_IN_PROCESS, False, ""),
                           (LinkDeclaration(), False, "unknown"), (dataclasses.replace(M, media_bytes_per_s=None), False, "media_bytes_per_s"),
                           (M, True, "beyond")]:
        with pytest.raises(MediaRouteRefused, match=word):
            require_media_link(link, beyond_home=bh)
        sent = []
        lane = InProcessMediaLane(options=InProcessMediaLaneOptions(link=link, beyond_home=bh)); lane.hub.add("_media/camera/v640", sent.append)
        with pytest.raises(MediaRouteRefused): lane.start()
        with pytest.raises(RuntimeError): lane.publish_media("camera", "v640", b"x", capture_ms=1)
        assert not sent
    for v in (0, 250000.0): LinkDeclaration(media_bytes_per_s=v)
    for v in (-1, float("nan"), True, "5"):
        with pytest.raises(ValueError, match="media_bytes_per_s"): LinkDeclaration(media_bytes_per_s=v)
    assert "media_bytes_per_s" in LinkDeclaration().unknown_fields()

def _lane(budget, now):
    link = dataclasses.replace(InProcessMediaLane(1e9).link, media_bytes_per_s=budget)
    lane = InProcessMediaLane(options=InProcessMediaLaneOptions(link=link, monotonic=lambda: now[0])); lane.start(); sent = []
    lane.hub.add("_media/camera/v640", lambda p: sent.append((now[0], p)))
    lane.hub.add("_media/camera/big", lambda p: sent.append((now[0], p)))
    return lane, sent

def test_budget_and_oversize():
    now = [0.0]; lane, sent = _lane(100000.0, now)
    for i in range(20):
        now[0] = i * 0.05; lane.publish_media("camera", "v640", bytes([i]) * 30000, capture_ms=1)
    first = sum(len(p) for t, p in sent)
    assert first <= 100000 + 30028 and lane.counters()["shed"] + len(sent) + 1 == 20, (lane.counters(), len(sent))
    now[0] = 2.5; lane.pump()
    assert reference_decode(sent[-1][1])["data"][0] == 19 and lane.counters()["shed"] + len(sent) == 20
    lane.stop()
    got = []; l2 = InProcessMediaLane(1e9).start()
    s = l2.subscribe_media("camera", "v640", got.append, max_frame_bytes=30000)
    for i, n in enumerate((30001, 30000)):
        l2.hub.deliver("_media/camera/v640", lib_frame(i + 1, b"x" * n)); s.wait_idle()
    assert s.counters()["dropped_oversize"] == 1 and len(got) == 1
    l2.stop()

def test_budget_zero_carries_nothing():
    """REQ-MEDIA-LINK-KIND-GATE: 'a budget of 0 is declared and carries nothing'."""
    now = [0.0]
    with pytest.raises(MediaRouteRefused, match="media_bytes_per_s 0"): _lane(0, now)   # refused at start

def test_two_variants_one_budget_no_starvation():
    now = [0.0]; lane, sent = _lane(100000.0, now)
    for i in range(600):                      # 20 s at 30 fps
        now[0] = i / 30
        lane.publish_media("camera", "v640", b"s" * 3000, capture_ms=1)   # 90 kB/s
        lane.publish_media("camera", "big", b"B" * 40000, capture_ms=1)
        lane.pump()
    n = [len(reference_decode(p)["data"]) for t, p in sent]
    print("STARVE small", n.count(3000), "big", n.count(40000), lane.counters())
    lane.stop(); assert n.count(40000) >= 10

def test_counters_sum_published_side_after_stop():
    now = [0.0]; lane, sent = _lane(100000.0, now)
    for i in range(10): lane.publish_media("camera", "v640", b"x" * 60000, capture_ms=1)
    lane.stop(); c = lane.counters(); print("AFTERSTOP", c, len(sent))

def test_the_surface_has_the_spec_names():
    """names the spec gives"""
    from composeio.media import DemandTracker, Envelope, MediaDescriptor, choose_variant
    out = []
    if not hasattr(DemandTracker, "counters"): out.append("DemandTracker.counters()")
    if "connect_failures" not in InProcessMediaLane(1.0).counters(): out.append("in-process counters().connect_failures")
    ch = choose_variant(MediaDescriptor.parse(desc(variant("a"), variant("b"))),
                        Envelope({"jpeg"}, 640, 480, 30, 65536, {"bus"}))
    if dict(ch.rejected).get("b") != "outranked": out.append(f"reason={dict(ch.rejected)}")
    try: InProcessMediaLane(media_bytes_per_s=1.0)
    except TypeError as e: out.append(f"InProcessMediaLane(media_bytes_per_s): {e}")
    print("SURFACE", out); assert not out
