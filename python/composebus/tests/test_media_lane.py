"""Acceptance tests, spec 108 [SPEC:BUS-MEDIA-LANE]: the composebus half.

The frame codec (CMP-MEDIA-FRAME-CODEC), the lane interface with its mailbox, holder and
counters (CMP-MEDIA-LANE-API), the in-process lane (CMP-MEDIA-LANE-IN-PROCESS) and the link
field (IF-MEDIA-LINK-DECLARATION). Each test is named after its scenario id. The MQTT lane, the
description, the choice, demand and the relay are tested in python/tests/media.

THE TEST DECODER AND ENCODER BELOW ARE WRITTEN FROM THE SPEC'S TABLE (IF-MEDIA-FRAME-HEADER),
field by field at the table's offsets, with the standard `struct` module. They do not import
the library, so a library that agreed with itself would still disagree with them.
"""
from __future__ import annotations

import dataclasses
import math
import struct
import threading
import time
from pathlib import Path

import pytest

#: The in-process lanes' budget in these tests (required, no default:
#: InProcessMediaLane(media_bytes_per_s, clock)); far above any test stream unless a test says so.
TEST_RATE = 1e9


def media_link(budget=TEST_RATE):
    """The in-process lane's link with ``budget`` (there is no LINK_IN_PROCESS_MEDIA constant)."""
    from composebus.media import InProcessMediaLane, InProcessMediaLaneOptions
    return InProcessMediaLane(budget).link

GOLDEN = Path(__file__).parent / "golden" / "media"


def golden_frame(n: int) -> bytes:
    """Golden frame ``n``: the bytes of the spec's golden header ``n`` and ``FF D8 FF D9``,
    kept as hex text (two hex digits a byte, spaces between) so every tool can read the file."""
    return bytes.fromhex((GOLDEN / f"golden-frame-{n}.hex").read_text(encoding="ascii"))

# --------------------------------------------------------------------------- #
# The spec's table, as data: (offset, struct format of the field, field name).
# --------------------------------------------------------------------------- #
SPEC_MAGIC = bytes([0x43, 0x4D, 0x45, 0x44])
SPEC_TABLE = (
    (0, "4s", "magic"),
    (4, "<B", "header_version"),
    (5, "<B", "header_length"),
    (6, "<I", "sequence"),
    (10, "<Q", "capture_ms"),
    (18, "<Q", "present_at_ms"),
    (26, "<H", "flags"),
)
SPEC_MIN_HEADER = 28


def spec_decode(buf: bytes):
    """Decode one frame by the spec's table and its rule (1); None when malformed."""
    if len(buf) < SPEC_MIN_HEADER:
        return None
    out = {}
    for offset, fmt, name in SPEC_TABLE:
        (out[name],) = struct.unpack_from(fmt, buf, offset)
    if out["magic"] != SPEC_MAGIC or out["header_version"] != 1:
        return None
    if out["header_length"] < SPEC_MIN_HEADER or out["header_length"] > len(buf):
        return None
    out["data"] = buf[out["header_length"]:]
    if not out["data"]:
        return None
    return out


def spec_encode(sequence, capture_ms, present_at_ms=0, flags=0, data=b"\xff\xd8\xff\xd9"):
    """Encode one version-1 frame by the spec's table."""
    head = bytearray(SPEC_MIN_HEADER)
    values = {"magic": SPEC_MAGIC, "header_version": 1, "header_length": 28,
              "sequence": sequence, "capture_ms": capture_ms,
              "present_at_ms": present_at_ms, "flags": flags}
    for offset, fmt, name in SPEC_TABLE:
        struct.pack_into(fmt, head, offset, values[name])
    return bytes(head) + data


class FakeClock:
    def __init__(self, t: float = 0.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _wait(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.002)
    return pred()


# --------------------------------------------------------------------------- #
# REQ-MEDIA-WIRE-FORMAT-WRITTEN
# --------------------------------------------------------------------------- #

def test_scen_media_wire_format_written_golden_frames():
    """SCEN-MEDIA-WIRE-FORMAT-WRITTEN-GOLDEN-FRAMES."""
    from composebus.media import (InProcessMediaLane, MalformedFrame, media_topic,
                                  pack_frame, unpack_frame, InProcessMediaLaneOptions)

    golden1, golden2 = golden_frame(1), golden_frame(2)
    assert len(golden1) == len(golden2) == 32
    expected = {
        "golden-frame-1": (golden1, dict(sequence=1, capture_ms=1798148400000,
                                         present_at_ms=0, flags=0)),
        "golden-frame-2": (golden2, dict(sequence=4294967295, capture_ms=1798148400040,
                                         present_at_ms=1798148400500, flags=0)),
    }
    for name, (buf, want) in expected.items():
        ours = spec_decode(buf)
        lib = unpack_frame(buf)
        for field, value in want.items():
            assert ours[field] == value, (name, field)
            assert getattr(lib, field) == value, (name, field)
        assert ours["data"] == lib.data == b"\xff\xd8\xff\xd9"
        # pack_frame byte for byte against the golden file and the test encoder
        packed = pack_frame(want["sequence"], want["capture_ms"], want["present_at_ms"],
                            want["flags"], b"\xff\xd8\xff\xd9")
        assert packed == buf == spec_encode(**want)

    # the copies, read by both decoders
    def with_byte(buf, offset, value):
        b = bytearray(buf)
        b[offset] = value
        return bytes(b)

    longer = bytearray(golden1)
    longer[5] = 29
    longer[28:28] = b"\x00"                      # one more header byte
    malformed = {
        "magic CMEE": with_byte(golden1, 3, 0x45),
        "header_version 2": with_byte(golden1, 4, 2),
        "header_length 27": with_byte(golden1, 5, 27),
        "27 bytes only": golden1[:27],
        "28 bytes, no codec bytes": golden1[:28],
    }
    ours = spec_decode(bytes(longer))
    lib = unpack_frame(bytes(longer))
    assert ours["data"] == lib.data == b"\xff\xd8\xff\xd9"
    assert lib.header_length == ours["header_length"] == 29
    assert lib.sequence == ours["sequence"] == 1

    lane = InProcessMediaLane(TEST_RATE)
    lane.start()
    got = []
    sub = lane.subscribe_media("test", "v640", got.append, max_frame_bytes=64)
    try:
        for name, buf in malformed.items():
            assert spec_decode(buf) is None, name
            with pytest.raises(MalformedFrame):
                unpack_frame(buf)
            lane.hub.deliver(media_topic("test", "v640"), buf)
        assert sub.wait_idle(2)
        assert sub.counters()["dropped_malformed"] == 5
        assert got == []
        # the control: a golden frame with one codec byte appended is accepted
        lane.hub.deliver(media_topic("test", "v640"), golden1 + b"\x00")
        assert sub.wait_idle(2)
        assert len(got) == 1 and got[0].data == b"\xff\xd8\xff\xd9\x00"
        assert spec_decode(golden1 + b"\x00")["data"] == b"\xff\xd8\xff\xd9\x00"
    finally:
        sub.close()
        lane.stop()


# --------------------------------------------------------------------------- #
# REQ-MEDIA-FRAME-DELIVERY
# --------------------------------------------------------------------------- #

def _sub_and_feed(seqs, lane=None):
    from composebus.media import InProcessMediaLane, media_topic, InProcessMediaLaneOptions
    lane = lane or InProcessMediaLane(TEST_RATE)
    if not lane.started:
        lane.start()
    got = []
    sub = lane.subscribe_media("test", "v640", lambda f: got.append(f.sequence),
                               max_frame_bytes=1024)
    for s in seqs:
        lane.hub.deliver(media_topic("test", "v640"), spec_encode(s, 1798148400000))
        assert sub.wait_idle(2)
    return lane, sub, got


def test_scen_media_frame_delivery_out_of_order():
    """SCEN-MEDIA-FRAME-DELIVERY-OUT-OF-ORDER."""
    lane, sub, got = _sub_and_feed([10, 9, 11])
    assert got == [10, 11]
    assert sub.counters()["dropped_out_of_order"] == 1
    sub.close()
    # after a delivered 4294967294: 4294967295, then 0 (the wrap is newer)
    _, sub2, got2 = _sub_and_feed([4294967294, 4294967295, 0], lane)
    assert got2 == [4294967294, 4294967295, 0]
    assert sub2.counters()["dropped_out_of_order"] == 0
    sub2.close()
    # the control: sequence 9 first on a fresh subscription is delivered
    _, sub3, got3 = _sub_and_feed([9], lane)
    assert got3 == [9]
    sub3.close()
    lane.stop()


def _stream(callback_sleep_s, seconds=5.0, fps=30):
    from composebus.media import InProcessMediaLane, InProcessMediaLaneOptions
    lane = InProcessMediaLane(TEST_RATE)
    lane.start()
    latest = [0]
    seen = []          # (frame sequence, latest sent when the callback began)

    def cb(frame):
        seen.append((frame.sequence, latest[0]))
        if callback_sleep_s:
            time.sleep(callback_sleep_s)

    sub = lane.subscribe_media("test", "v640", cb, max_frame_bytes=4096)
    data = b"\xff\xd8" + b"\x00" * 1000 + b"\xff\xd9"
    n = int(seconds * fps)
    start = time.monotonic()
    for i in range(n):
        target = start + i / fps
        delay = target - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        lane.publish_media("test", "v640", data, capture_ms=int(time.time() * 1000))
        latest[0] = i + 1
    assert sub.wait_idle(5)
    c = sub.counters()
    sub.close()
    lane.stop()
    return n, seen, c


def test_scen_media_frame_delivery_slow_callback():
    """SCEN-MEDIA-FRAME-DELIVERY-SLOW-CALLBACK."""
    n, seen, c = _stream(0.2)
    assert c["superseded"] > 0
    assert c["delivered"] < n
    seqs = [s for s, _ in seen]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs), "an older frame after a newer one"
    for seq, latest in seen:
        assert seq >= latest - 1, f"frame {seq} was not the newest ({latest}) when its callback began"
    assert c["received"] == (c["delivered"] + c["superseded"] + c["dropped_oversize"]
                             + c["dropped_malformed"] + c["dropped_out_of_order"])
    # the control: a fast callback supersedes nothing, or close to it
    n2, seen2, c2 = _stream(0.0, seconds=2.0)
    assert c2["superseded"] <= 3
    assert c2["delivered"] >= n2 - 3


# --------------------------------------------------------------------------- #
# REQ-MEDIA-TIME
# --------------------------------------------------------------------------- #

def _time_run(link):
    from composebus.media import InProcessMediaLane, media_topic, InProcessMediaLaneOptions
    clock = FakeClock(1798148400.0)                 # bus time, unix seconds
    lane = InProcessMediaLane(clock=clock, options=InProcessMediaLaneOptions(link=link))
    lane.start()
    got = []
    sub = lane.subscribe_media("test", "v640", got.append, max_frame_bytes=64)
    lates, degraded = [], []
    for seq, present_at_ms in ((1, 1798148399000), (2, 1798148401000), (3, 0)):
        lane.hub.deliver(media_topic("test", "v640"),
                         spec_encode(seq, 1798148399900, present_at_ms))
        assert sub.wait_idle(2)
        lates.append(sub.counters()["late"])
        degraded.append(sub.counters()["present_at_degraded"])
    out = (got, lates, degraded, sub.last_age_ms)
    sub.close()
    lane.stop()
    return out


def test_scen_media_time_late_and_age():
    """SCEN-MEDIA-TIME-LATE-AND-AGE, in both cases of the time rule (REQ-MEDIA-TIME):

    * on a lane link that declares clock_shared True, present_at is acted on: a late frame is
      delivered at once and counted `late`, an early one is delivered at once;
    * on a lane link that does not (None, as the in-process and MQTT lanes declare, or False),
      present_at is treated as NOW and counted in `present_at_degraded`; `late` is never counted.

    age_ms is given in both. The control: a frame with no present_at (0 on the wire) is never
    late and never degraded."""
    shared = dataclasses.replace(media_link(), clock_shared=True)
    got, lates, degraded, last_age = _time_run(shared)
    assert [f.sequence for f in got] == [1, 2, 3]          # each delivered at once
    assert lates == [1, 1, 1]
    assert degraded == [0, 0, 0]
    assert got[0].age_ms == 100 and last_age == 100
    assert got[0].present_at == pytest.approx(1798148399.0)
    assert got[1].present_at == pytest.approx(1798148401.0)
    assert got[2].present_at is None                      # the control

    assert media_link().clock_shared is None
    for clock_shared in (None, False):
        link = dataclasses.replace(media_link(), clock_shared=clock_shared)
        got, lates, degraded, last_age = _time_run(link)
        assert [f.sequence for f in got] == [1, 2, 3]
        assert [f.present_at for f in got] == [None, None, None]     # treated as now
        assert lates == [0, 0, 0]
        assert degraded == [1, 2, 2]                      # the control frame is not counted
        assert got[0].age_ms == 100 and last_age == 100


def _stall_run(gap_s):
    from composebus.media import InProcessMediaLane, media_topic, InProcessMediaLaneOptions
    mono = FakeClock(0.0)
    lane = InProcessMediaLane(TEST_RATE, options=InProcessMediaLaneOptions(monotonic=mono))
    lane.start()
    got = []
    sub = lane.subscribe_media("test", "v640", lambda f: got.append(f.sequence),
                               max_frame_bytes=64, no_signal_after_ms=3000)
    topic = media_topic("test", "v640")
    trace = []                                     # (milliseconds, stalled)
    seq = 100
    for k in range(11):                            # frames each 100 ms for 1 second
        mono.t = k * 100 / 1000
        lane.hub.deliver(topic, spec_encode(seq, 1))
        assert sub.wait_idle(2)
        trace.append((k * 100, sub.stalled))
        seq += 1
    last_ms = 1000
    for k in range(1, int(gap_s * 10) + 1):        # then none for gap_s seconds
        ms = last_ms + k * 100
        mono.t = ms / 1000
        trace.append((ms, sub.stalled))
    last = last_ms
    return lane, sub, got, trace, last, topic, mono


def test_scen_media_time_stalled_lane():
    """SCEN-MEDIA-TIME-STALLED-LANE."""
    lane, sub, got, trace, last, topic, mono = _stall_run(5.0)
    assert trace[-1][0] == 6000
    for ms, stalled in trace:
        if ms < last + 3000:
            assert stalled is False, ms
        else:
            assert stalled is True, ms
    # a frame with a sequence lower than the last is accepted, because a stall ended
    lane.hub.deliver(topic, spec_encode(5, 1))
    assert sub.wait_idle(2)
    assert got[-1] == 5
    assert sub.stalled is False
    assert sub.counters()["dropped_out_of_order"] == 0
    sub.close()
    lane.stop()

    # the control: with frames still arriving, `stalled` never turns true
    from composebus.media import InProcessMediaLane, InProcessMediaLaneOptions
    mono2 = FakeClock(0.0)
    lane2 = InProcessMediaLane(TEST_RATE, options=InProcessMediaLaneOptions(monotonic=mono2))
    lane2.start()
    sub2 = lane2.subscribe_media("test", "v640", lambda f: None, max_frame_bytes=64,
                                 no_signal_after_ms=3000)
    for i in range(70):                            # 7 seconds, a frame each 100 ms
        mono2.t = i * 0.1
        lane2.hub.deliver(topic, spec_encode(i + 1, 1))
        assert sub2.wait_idle(2)
        assert sub2.stalled is False
    sub2.close()
    lane2.stop()


def test_no_signal_after_ms_defaults_to_2000():
    """Q-MEDIA-NO-SIGNAL-DEFAULT: 2000 ms (one number with
    MAKER-SPEC-CAMBUS IF-MEDIA-VIEW). Control: an explicit value is kept."""
    from composebus.media import DEFAULT_NO_SIGNAL_AFTER_MS, InProcessMediaLane, InProcessMediaLaneOptions
    assert DEFAULT_NO_SIGNAL_AFTER_MS == 2000
    mono = FakeClock(0.0)
    lane = InProcessMediaLane(TEST_RATE, options=InProcessMediaLaneOptions(monotonic=mono))
    lane.start()
    sub = lane.subscribe_media("test", "v640", lambda f: None, max_frame_bytes=64)
    assert sub.no_signal_after_ms == 2000
    mono.t = 1.999
    assert sub.stalled is False
    mono.t = 2.0
    assert sub.stalled is True
    sub2 = lane.subscribe_media("test", "v360", lambda f: None, max_frame_bytes=64,
                                no_signal_after_ms=5000)
    assert sub2.no_signal_after_ms == 5000
    sub.close()
    sub2.close()
    lane.stop()


# --------------------------------------------------------------------------- #
# REQ-MEDIA-OVER-BUDGET-AND-OVERSIZE
# --------------------------------------------------------------------------- #

def _budget_run(budget):
    from composebus.media import InProcessMediaLane, media_topic, InProcessMediaLaneOptions
    mono = FakeClock(0.0)
    link = dataclasses.replace(media_link(), media_bytes_per_s=budget)
    lane = InProcessMediaLane(options=InProcessMediaLaneOptions(link=link, monotonic=mono))
    lane.start()
    wire = []                                     # (fake time, payload) as the wire saw it
    lane.hub.tap(media_topic("test", "v640"), lambda p: wire.append((mono.t, p)))
    frames = []
    for i in range(20):                           # 20 frames of 30000 bytes in 1 second
        mono.t = i * 0.05
        data = bytes([0xFF, 0xD8]) + bytes([i]) * 29996 + bytes([0xFF, 0xD9])
        frames.append(data)
        lane.publish_media("test", "v640", data, capture_ms=1798148400000 + i * 50)
    t = 1.0
    while t <= 3.0 + 1e-9:                        # then idles 2 seconds
        mono.t = t
        lane.pump()
        t += 0.05
    return lane, wire, frames, mono


def test_scen_media_over_budget_and_oversize_dropped_and_counted():
    """SCEN-MEDIA-OVER-BUDGET-AND-OVERSIZE-DROPPED-AND-COUNTED."""
    lane, wire, frames, mono = _budget_run(100000.0)
    first_second = sum(len(p) for t, p in wire if t < 1.0)
    assert first_second <= 100000 + 30028
    c = lane.counters()
    assert c["shed"] + c["published"] == 20
    assert c["shed"] > 0
    # the frame held at the end of the second goes out when the window allows, the newest
    late = [(t, p) for t, p in wire if t >= 1.0]
    assert len(late) == 1
    assert spec_decode(late[0][1])["data"] == frames[-1]
    assert late[0][0] >= 1.0

    # oversize at the receiver: max_frame_bytes 30000, a frame of 30001 then one of 30000
    got = []
    sub = lane.subscribe_media("test", "v640", got.append, max_frame_bytes=30000)
    mono.t = 5.0
    lane.publish_media("test", "v640", b"\xff\xd8" + b"\x01" * 29997 + b"\xff\xd9",
                       capture_ms=1)
    assert sub.wait_idle(2)
    mono.t = 7.0
    lane.publish_media("test", "v640", b"\xff\xd8" + b"\x02" * 29996 + b"\xff\xd9",
                       capture_ms=2)
    assert sub.wait_idle(2)
    assert sub.counters()["dropped_oversize"] == 1
    assert [len(f.data) for f in got] == [30000]
    sub.close()
    lane.stop()

    # the control: a publisher whose budget is above the stream sheds 0 (a budget of None, the
    # spec's control, can no longer start: media_bytes_per_s is required on a lane link; see
    # test_a_lane_link_of_unknown_rate_is_refused)
    lane2, wire2, _, _ = _budget_run(1e9)
    assert lane2.counters()["shed"] == 0
    assert lane2.counters()["published"] == 20 == len(wire2)
    lane2.stop()


# --------------------------------------------------------------------------- #
# REQ-MEDIA-LINK-KIND-GATE (the link field; the route refusal is in python/tests/media)
# --------------------------------------------------------------------------- #

def test_scen_media_link_kind_gate_declaration_field():
    """SCEN-MEDIA-LINK-KIND-GATE-DECLARATION-FIELD."""
    from composebus.transport_contract import LinkDeclaration
    assert LinkDeclaration(media_bytes_per_s=0).media_bytes_per_s == 0
    assert LinkDeclaration(media_bytes_per_s=250000.0).media_bytes_per_s == 250000.0
    for bad in (-1, math.nan, True, "5"):
        with pytest.raises(ValueError, match="media_bytes_per_s"):
            LinkDeclaration(media_bytes_per_s=bad)
    assert "media_bytes_per_s" in LinkDeclaration().unknown_fields()
    # the control: a declaration with the field set does not list it
    assert "media_bytes_per_s" not in LinkDeclaration(
        media_bytes_per_s=1.0).unknown_fields()


def test_the_media_route_gate_refuses_unknown_and_undeclared_kinds():
    """require_media_link: carried_kinds None (unknown) and a set without media are refused,
    naming the link; a set holding media passes (the control)."""
    from composebus.media import MediaRouteRefused, require_media_link
    from composebus.transport_contract import LINK_IN_PROCESS, LinkDeclaration
    for link in (LinkDeclaration(), LINK_IN_PROCESS, None, "media"):
        with pytest.raises(MediaRouteRefused, match="the test link"):
            require_media_link(link, name="the test link")
    require_media_link(media_link(), name="the test link")
    from composebus.media import InProcessMediaLane, InProcessMediaLaneOptions
    assert InProcessMediaLane(250000.0).link == dataclasses.replace(
        LINK_IN_PROCESS, carried_kinds=frozenset({"media"}), media_bytes_per_s=250000.0)


def test_publish_media_refuses_bad_arguments_naming_them():
    """IF-MEDIA-LIBRARY-SURFACE: publish_media raises ValueError naming the argument."""
    from composebus.media import InProcessMediaLane, InProcessMediaLaneOptions
    lane = InProcessMediaLane(TEST_RATE)
    lane.start()
    good = dict(capture_ms=1)
    cases = [
        (("Bad", "v640", b"\xff\xd8"), good, "lane"),
        (("test", "v/640", b"\xff\xd8"), good, "variant"),
        (("test", "v640", b""), good, "data"),
        (("test", "v640", "text"), good, "data"),
        (("test", "v640", b"\xff\xd8"), dict(capture_ms=-1), "capture_ms"),
        (("test", "v640", b"\xff\xd8"), dict(capture_ms=1.5), "capture_ms"),
        (("test", "v640", b"\xff\xd8"), dict(capture_ms=True), "capture_ms"),
        (("test", "v640", b"\xff\xd8"), dict(capture_ms=1, present_at=0.0), "present_at"),
        (("test", "v640", b"\xff\xd8"), dict(capture_ms=1, present_at=math.inf), "present_at"),
    ]
    for args, kw, name in cases:
        with pytest.raises(ValueError, match=name):
            lane.publish_media(*args, **kw)
    assert lane.counters()["published"] == 0
    # the control: good arguments publish
    assert lane.publish_media("test", "v640", b"\xff\xd8", capture_ms=1,
                              present_at=1798148400.5) is True
    assert lane.counters()["published"] == 1
    lane.stop()


def test_sequence_numbering_is_per_lane_and_variant_and_wraps():
    """IF-MEDIA-FRAME-HEADER sequence: first frame 1, plus 1 each frame, per (lane, variant),
    4294967295 to 0. present_at seconds become milliseconds, rounded."""
    from composebus.media import InProcessMediaLane, media_topic, InProcessMediaLaneOptions
    lane = InProcessMediaLane(TEST_RATE)
    lane.start()
    wire = {}
    for v in ("v640", "v360"):
        lane.hub.tap(media_topic("test", v), lambda p, v=v: wire.setdefault(v, []).append(p))
    for _ in range(3):
        lane.publish_media("test", "v640", b"\xff\xd8", capture_ms=7, present_at=1798148400.5004)
    lane.publish_media("test", "v360", b"\xff\xd8", capture_ms=7)
    assert [spec_decode(p)["sequence"] for p in wire["v640"]] == [1, 2, 3]
    assert [spec_decode(p)["sequence"] for p in wire["v360"]] == [1]
    assert spec_decode(wire["v640"][0])["present_at_ms"] == 1798148400500
    assert spec_decode(wire["v360"][0])["present_at_ms"] == 0
    lane._seq[("test", "v640")] = 4294967294          # noqa: SLF001 - jump to the wrap
    lane.publish_media("test", "v640", b"\xff\xd8", capture_ms=7)
    lane.publish_media("test", "v640", b"\xff\xd8", capture_ms=7)
    assert [spec_decode(p)["sequence"] for p in wire["v640"][3:]] == [4294967295, 0]
    lane.stop()


def test_the_counter_sum_holds_for_a_mixed_feed():
    """REQ-MEDIA-FRAME-DELIVERY: received = delivered + superseded + the three dropped_
    counters + the frame waiting in the slot (0 or 1), with a callback held mid-run."""
    from composebus.media import InProcessMediaLane, media_topic, InProcessMediaLaneOptions
    lane = InProcessMediaLane(TEST_RATE)
    lane.start()
    gate = threading.Event()
    sub = lane.subscribe_media("test", "v640", lambda f: gate.wait(5), max_frame_bytes=8)
    topic = media_topic("test", "v640")
    feed = [spec_encode(1, 1), spec_encode(2, 1), b"junk", spec_encode(1, 1),
            spec_encode(3, 1, data=b"\xff\xd8" + b"\x00" * 20), spec_encode(4, 1),
            spec_encode(5, 1)]
    for p in feed:
        lane.hub.deliver(topic, p)
    c = sub.counters()
    waiting = sub.waiting()
    assert waiting in (0, 1)
    assert c["received"] == 7
    assert c["received"] == (c["delivered"] + c["superseded"] + c["dropped_oversize"]
                             + c["dropped_malformed"] + c["dropped_out_of_order"] + waiting)
    gate.set()
    assert sub.wait_idle(5)
    c = sub.counters()
    assert c["received"] == (c["delivered"] + c["superseded"] + c["dropped_oversize"]
                             + c["dropped_malformed"] + c["dropped_out_of_order"])
    assert (c["dropped_malformed"], c["dropped_oversize"], c["dropped_out_of_order"]) == (1, 1, 1)
    sub.close()
    lane.stop()


def test_a_lane_link_of_unknown_rate_is_refused():
    """A link of unknown rate is read as the weakest: a lane link whose media_bytes_per_s is None is refused at start, before anything
    is sent, naming the field. The control: the same link with a rate starts and sends."""
    from composebus.media import (InProcessMediaLane, MediaRouteRefused,
                                  media_topic, require_media_link, InProcessMediaLaneOptions)
    unknown = dataclasses.replace(media_link(), media_bytes_per_s=None)
    with pytest.raises(MediaRouteRefused, match="media_bytes_per_s"):
        require_media_link(unknown)
    lane = InProcessMediaLane(options=InProcessMediaLaneOptions(link=unknown))
    wire = []
    lane.hub.tap(media_topic("test", "v640"), wire.append)
    with pytest.raises(MediaRouteRefused, match="media_bytes_per_s"):
        lane.start()
    assert lane.started is False and wire == []
    # the control
    rated = dataclasses.replace(unknown, media_bytes_per_s=250000.0)
    lane2 = InProcessMediaLane(options=InProcessMediaLaneOptions(hub=lane.hub, link=rated))
    lane2.start()
    assert lane2.publish_media("test", "v640", b"\xff\xd8", capture_ms=1) is True
    assert len(wire) == 1
    lane2.stop()


def test_a_lane_marked_beyond_the_home_network_is_refused():
    """A link beyond the home network carries state, event and log one way only, never media: a lane the operator marks beyond_home is
    refused at start, whatever its link declares. The control: the same lane unmarked starts."""
    from composebus.media import InProcessMediaLane, MediaRouteRefused, require_media_link, InProcessMediaLaneOptions
    with pytest.raises(MediaRouteRefused, match="beyond the home network"):
        require_media_link(media_link(), beyond_home=True)
    with pytest.raises(ValueError, match="beyond_home"):
        require_media_link(media_link(), beyond_home="yes")
    lane = InProcessMediaLane(TEST_RATE, options=InProcessMediaLaneOptions(beyond_home=True))
    with pytest.raises(MediaRouteRefused, match="beyond the home network"):
        lane.start()
    assert lane.started is False
    InProcessMediaLane(TEST_RATE, options=InProcessMediaLaneOptions(beyond_home=False)).start().stop()        # the control


def test_late_and_age_are_judged_by_the_bus_time():
    """Late and age are judged with the kernel's bus_time(), not the raw wall clock.
    The bus's wall clock is set an hour ahead of this host's: a frame whose present_at is half an
    hour ahead of the host is late by the bus and not by time.time(). The control: the same frame
    on a lane given no bus (its own held wall clock) is not late."""
    from composebus.bus import ComposeIOBus
    from composebus.media import InProcessMediaLane, media_topic, InProcessMediaLaneOptions
    shared = dataclasses.replace(media_link(), clock_shared=True)
    bus = ComposeIOBus(bus_id="media-time")
    ahead = time.time() + 3600.0
    bus._wall_clock = lambda: ahead                      # noqa: SLF001 - the bus's clock source
    assert bus.bus_time() == ahead
    present_at_ms = int((time.time() + 1800.0) * 1000)
    capture_ms = int((ahead - 2.0) * 1000)
    results = []
    for lane in (InProcessMediaLane(clock=bus.bus_time,
                                    options=InProcessMediaLaneOptions(link=shared)), InProcessMediaLane(options=InProcessMediaLaneOptions(link=shared))):
        lane.start()
        got = []
        sub = lane.subscribe_media("test", "v640", got.append, max_frame_bytes=64)
        lane.hub.deliver(media_topic("test", "v640"), spec_encode(1, capture_ms, present_at_ms))
        assert sub.wait_idle(2)
        results.append((sub.counters()["late"], got[0].age_ms))
        sub.close()
        lane.stop()
    (late_bus, age_bus), (late_own, age_own) = results
    assert late_bus == 1 and 1900 <= age_bus <= 2100
    assert late_own == 0 and age_own == 0                # the host clock is behind capture_ms


def test_a_frame_too_large_for_the_lane_raises_its_own_value_error():
    """A frame over the link's ``max_payload_bytes`` raises ``MediaFrameTooLarge``, a
    ``ValueError``, so a publisher can skip that frame alone; a bad argument raises a
    ``ValueError`` that is not one. The control: a frame that fits is sent."""
    from composebus.media import (InProcessMediaLane, InProcessMediaLaneOptions,
                                  MediaFrameTooLarge)
    link = dataclasses.replace(media_link(), max_payload_bytes=128)
    lane = InProcessMediaLane(options=InProcessMediaLaneOptions(link=link)).start()
    try:
        assert lane.publish_media("test", "v", b"x" * 100, capture_ms=1) is True
        assert issubclass(MediaFrameTooLarge, ValueError)
        with pytest.raises(MediaFrameTooLarge, match="max_payload_bytes 128"):
            lane.publish_media("test", "v", b"x" * 101, capture_ms=1)
        with pytest.raises(ValueError) as bad:
            lane.publish_media("test", "v", b"", capture_ms=1)
        assert not isinstance(bad.value, MediaFrameTooLarge)
    finally:
        lane.stop()


def test_published_count_is_per_lane_and_variant_and_counts_only_frames_sent():
    """``published_count(lane, variant)`` rises when a frame of that lane and variant is handed
    to the network: not for a failed send, not for a held frame until it goes out, and not for
    another variant's frames."""
    from composebus.media import InProcessMediaLane
    lane = InProcessMediaLane(TEST_RATE).start()
    try:
        assert lane.published_count("test", "a") == 0
        assert lane.publish_media("test", "a", b"x", capture_ms=1) is True
        assert (lane.published_count("test", "a"), lane.published_count("test", "b")) == (1, 0)
        lane._send = lambda *a: False
        assert lane.publish_media("test", "a", b"x", capture_ms=1) is False
        assert lane.published_count("test", "a") == 1
        del lane._send
        lane._ready = lambda *a: False
        assert lane.publish_media("test", "a", b"x", capture_ms=1) is False
        assert lane.published_count("test", "a") == 1
        del lane._ready
        lane.pump()
        assert lane.published_count("test", "a") == 2
    finally:
        lane.stop()
