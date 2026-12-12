"""CANTransport on a REAL backend, native per [DD-CAN-NATIVE-PER-TIER]
(composebus 0.1.6, [REQ-CAN-TRANSPORT-DECLARATION]).

Before this, `CANTransport.start()` on a non-loopback backend called
`open_can(channel, bitrate=...)`, which the stdlib SocketCAN reader does not
take (TypeError), then used python-can's `recv()` / `shutdown()` and frame
attributes on a reader that has `read_frame()` / `close()` and returns
`(arb, eff, data)`. No test reached that path, because every test ran on the
loopback backend.

These tests put a MOCKED reader behind `open_can`: the real
`MockCanReader` decode (the SAME `parse_can_frame` the AF_CAN reader runs),
plus a recording `send`. They cover start with no bitrate, send with eff,
receive, and close.
"""
from __future__ import annotations

import threading
import time

import pytest

import composeio.peer.socketcan as socketcan
from composeio.peer.socketcan import MockCanReader
from composeio.transport import BusMessage, MessageType
from composeio.transport_can import (
    CANTransport, _ns_hash, decode_arbitration_id, encode_arbitration_id,
)

NS = "native/pump"


class RecordingReader(MockCanReader):
    """A mocked native reader: MockCanReader's receive (the real decode),
    a `send(arb, data, *, eff=False)` that records, and a `close` that counts."""

    def __init__(self, channel: str):
        super().__init__()
        self.channel = channel
        self.sent: list[tuple[int, bytes, bool]] = []
        self.closed = 0
        self._ready = threading.Event()

    def send(self, arb: int, data: bytes, *, eff: bool = False) -> None:
        self.sent.append((arb, bytes(data), eff))

    def read_frame(self, timeout=None):
        frame = super().read_frame(timeout)
        if frame is None and timeout:
            time.sleep(min(timeout, 0.01))      # a real read blocks; do not spin
        return frame

    def close(self) -> None:
        self.closed += 1
        super().close()


@pytest.fixture
def reader(monkeypatch):
    """Replace the native `open_can` with one that has ITS signature: a
    channel and nothing else, so a bitrate passed to it raises TypeError as
    the real one does."""
    made: list[RecordingReader] = []

    def open_can(channel: str = "can0") -> RecordingReader:
        r = RecordingReader(channel)
        made.append(r)
        return r

    monkeypatch.setattr(socketcan, "open_can", open_can)
    yield made


def _wait_for(pred, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def test_start_on_a_real_backend_opens_the_native_reader_with_no_bitrate(reader):
    t = CANTransport(channel="can0", bitrate=250000, node_id=3)
    assert t.backend == "socketcan"
    t.start()                                    # TypeError before the native reader path
    try:
        assert [r.channel for r in reader] == ["can0"]
        assert t.is_connected is True
        # [REQ-TRANSPORT-DECLARED-RATES]: the declared rate is from the EXPLICIT config bitrate.
        assert t.profile.link.max_send_msgs_per_s == 250000 / 160 * 0.4
    finally:
        t.stop()


def test_send_puts_an_extended_frame_on_the_native_reader(reader):
    t = CANTransport(channel="can0", node_id=3)
    t.start()
    try:
        t.send(BusMessage(namespace=NS, type=MessageType.STATE, value=1,
                          scope="global"))
        (r,) = reader
        assert len(r.sent) == 1
        arb, data, eff = r.sent[0]
        assert eff is True, "[BP-CAN-ID] v2 is a 29-bit id: an extended frame"
        ns_hash, mtype, scope, src = decode_arbitration_id(arb)
        assert (ns_hash, mtype, scope, src) == (
            _ns_hash(NS), MessageType.STATE, "global", 3)
        assert data == CANTransport._encode_value(1)
    finally:
        t.stop()


#: A name whose whole [BP-CAN-ID] v2 id, at priority 0, fits in 11 bits
#: (ns hash 0x000D): so a STANDARD frame with that id would decode to it, and
#: only the eff check keeps it out.
STD_NS = "native/std842"


def test_receive_delivers_an_extended_frame_and_ignores_a_standard_one(reader):
    t = CANTransport(channel="can0", node_id=3)
    got: list[BusMessage] = []
    t.subscribe(NS, got.append)
    t.subscribe(STD_NS, got.append)
    t.start()
    try:
        (r,) = reader
        std_arb = encode_arbitration_id(STD_NS, MessageType.STATE, "local", 5,
                                        priority=0)
        assert std_arb <= 0x7FF and _ns_hash(STD_NS) == 0x000D
        r.inject(std_arb, CANTransport._encode_value(9), eff=False)
        arb = encode_arbitration_id(NS, MessageType.STATE, "global", 5)
        r.inject(arb, CANTransport._encode_value(7), eff=True)
        assert _wait_for(lambda: len(got) >= 1)
        time.sleep(0.05)
        assert [(m.namespace, m.value, m.source) for m in got] == [
            (NS, 7, "can:can0:node5")]
        assert got[0].arrived_via == "can:5"
    finally:
        t.stop()


def test_stop_closes_the_native_reader_and_ends_the_rx_thread(reader):
    t = CANTransport(channel="can0", node_id=3)
    before = set(threading.enumerate())
    t.start()
    (r,) = reader
    rx = [th for th in set(threading.enumerate()) - before
          if th.name == "can-rx:can0"]
    assert len(rx) == 1
    t.stop()
    assert r.closed == 1
    assert t.is_connected is False
    rx[0].join(timeout=3)
    assert not rx[0].is_alive()


def test_a_gateway_on_a_real_backend_hears_its_own_id_through_the_reader(
        reader, monkeypatch):
    """The start listen ([REQ-CAN-GATEWAY-OWN-ID-HEARD]) is fed by the native
    rx loop: a frame with the gateway's own src makes start() refuse."""
    import composeio.peer.socketcan as sc

    def open_can(channel: str = "can0") -> RecordingReader:
        r = RecordingReader(channel)
        r.inject(encode_arbitration_id(NS, MessageType.STATE, "global", 12),
                 CANTransport._encode_value(1), eff=True)
        reader.append(r)
        return r

    monkeypatch.setattr(sc, "open_can", open_can)
    t = CANTransport(channel="can0", node_id=12, gateway=True)
    with pytest.raises(ValueError, match="node id 12"):
        t.start()
    assert reader[-1].closed == 1


class SlowReader(RecordingReader):
    """A reader whose empty read blocks 100 ms, as a real read with a timeout
    does: a quick stop() and start() then always lands while the old rx thread
    is inside read_frame, so a thread that does not end is seen every run."""

    def read_frame(self, timeout=None):
        frame = MockCanReader.read_frame(self, timeout)
        if frame is None:
            time.sleep(0.1)
        return frame


def test_quick_restarts_leave_one_rx_thread(monkeypatch):
    """Regression: quick restarts leave one rx thread.
    Before the fix the rx loop ran `while self._started and self._can is not
    None`, so a thread from before a stop() and start() saw the NEW reader and
    kept going: three quick restarts left four `can-rx:can0` threads reading
    one socket. Each thread now ends when its own reader is no longer the
    transport's."""
    made: list[SlowReader] = []

    def open_can(channel: str = "can0") -> SlowReader:
        r = SlowReader(channel)
        made.append(r)
        return r

    monkeypatch.setattr(socketcan, "open_can", open_can)

    def rx_threads():
        return [th for th in threading.enumerate()
                if th.name == "can-rx:can0" and th.is_alive()]

    assert _wait_for(lambda: rx_threads() == [], timeout=2.0), \
        "a can-rx:can0 thread from an earlier test is still alive"
    t = CANTransport(channel="can0", node_id=3)
    t.start()
    try:
        time.sleep(0.02)                 # the first thread is inside read_frame
        for _ in range(3):
            t.stop()
            t.start()
        assert len(made) == 4
        # Every stale thread is past its 100 ms read well before 1 s.
        assert _wait_for(lambda: len(rx_threads()) == 1, timeout=1.0), \
            [th.name for th in rx_threads()]
        time.sleep(0.3)                  # and it stays at one
        assert len(rx_threads()) == 1
        # The one thread left reads the CURRENT reader.
        got: list[BusMessage] = []
        t.subscribe(NS, got.append)
        made[-1].inject(encode_arbitration_id(NS, MessageType.STATE, "global", 5),
                        CANTransport._encode_value(4), eff=True)
        assert _wait_for(lambda: len(got) == 1)
        assert got[0].value == 4
    finally:
        t.stop()
    assert _wait_for(lambda: rx_threads() == [], timeout=1.0)
