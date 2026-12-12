"""A peer session ends only when its socket closes, and a close reaches the far end.

Regression tests for two faults that together failed
SCEN-PEER-HUB-SECOND-SESSION-WITH-A-LIVE-PEER-ID on Linux, and only there:

1. A PeerLink's socket kept `create_connection`'s connect_timeout as its read
   timeout, so a session that carried no frame for that long ended and the link
   reconnected. There is no heartbeat in this design (RISK-PEER-HALF-OPEN-SESSION):
   a session lives until its socket closes, however quiet it is.
2. MuxConn closed its socket with a bare close(), often from the writer thread
   while the reader thread was blocked in recv() on it (a hello_reject is sent
   that way). Linux keeps such a socket open until that recv() returns, so the far
   end saw no end of stream and the reader thread stayed blocked. macOS closes it
   at once, which is why the fault never showed there.
"""

import json
import socket
import struct
import threading
import time

from composebus.peer import frame as F
from composebus.peer.frame import MuxConn


def _wait_until(predicate, timeout=5.0, step=0.01):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


def _send(sock, obj):
    body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    sock.sendall(struct.pack(">I", len(body)) + body)


def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None  # end of stream
        buf += chunk
    return buf


def _recv_frame(sock):
    head = _recv_exact(sock, 4)
    if head is None:
        return None
    body = _recv_exact(sock, struct.unpack(">I", head)[0])
    return None if body is None else json.loads(body.decode("utf-8"))


def _loopback_pair():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    far = socket.create_connection(srv.getsockname())
    near, _ = srv.accept()
    srv.close()
    return near, far


def test_an_idle_link_session_outlives_its_connect_timeout(segment_factory):
    """A session with no traffic for several times connect_timeout stays the same
    session: the hub still counts it and the link has not reconnected."""
    seg = segment_factory(["quiet/*"], connect_timeout=0.3)
    assert _wait_until(lambda: seg.link.is_connected and seg.hub.session_count == 1)

    time.sleep(1.2)  # four times connect_timeout, and not one frame either way

    assert seg.hub.session_count == 1
    assert seg.link.is_connected is True
    assert seg.link.reconnect_count == 0


def test_a_close_from_another_thread_ends_the_stream_at_the_far_end():
    """close() called while the reader thread is blocked in recv(): the far end
    reads end of stream at once, and the reader thread ends."""
    near, far = _loopback_pair()
    conn = MuxConn(near, on_frame=lambda c, f: None, name="close-probe")
    conn.start()
    time.sleep(0.1)  # the reader is now blocked in recv()

    conn.close()  # from this (main) thread, as hub.stop() and link.stop() do

    far.settimeout(2.0)
    started = time.monotonic()
    try:
        data = far.recv(16)
    except socket.timeout:
        data = None
    elapsed = time.monotonic() - started
    far.close()
    assert data == b"", f"the far end read {data!r} after {elapsed:.3f}s, not end of stream"
    assert elapsed < 1.0
    assert _wait_until(lambda: not any(t.name == "close-probe-r" and t.is_alive()
                                       for t in threading.enumerate()), timeout=1.0)


def test_a_refused_hello_is_followed_by_end_of_stream(segment_factory):
    """A hello that claims a live session's peer_id gets hello_reject
    peer-id-in-use and then end of stream, at once: the refused peer does not
    have to wait out a timeout of its own to learn the session is over."""
    seg = segment_factory(["quiet/*"])
    assert _wait_until(lambda: seg.link.is_connected and seg.hub.session_count == 1)

    raw = socket.create_connection(("127.0.0.1", seg.hub.port), timeout=3.0)
    try:
        _send(raw, {"ch": F.CH_HELLO, "token": "TESTTOKEN", "subs": ["quiet/*"],
                    "peer_id": seg.link.transport_id, F.VERSION_KEY: F.PEER_VERSION})
        reject = _recv_frame(raw)
        started = time.monotonic()
        try:
            after = _recv_frame(raw)
            outcome = "end of stream" if after is None else f"frame {after!r}"
        except socket.timeout:
            outcome = "nothing (timed out)"
        elapsed = time.monotonic() - started
    finally:
        raw.close()

    assert reject is not None and reject.get("ch") == F.CH_HELLO_REJECT
    assert reject.get("reason") == "peer-id-in-use"
    assert outcome == "end of stream", f"after the reject the peer read {outcome}"
    assert elapsed < 1.0
    assert seg.hub.session_count == 1
