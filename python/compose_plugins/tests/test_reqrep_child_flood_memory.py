"""Memory under the flood (nothing grows without bound; at most 192 MiB), measured at its PEAK, and the writer's rules for
owed endings: they count in queue_bytes, never in queue_limit, and one ending larger than
queue_bytes still enters an empty queue.

The suite's flood child (FLOOD), Desk and TOwner are used for mechanics only. The other flood
test reads RSS after the child has ended; these sample it every 10 ms during the flood."""
from __future__ import annotations

import gc
import os
import socket
import threading
import time

import psutil
import pytest

from compose_plugins.requests import request_namespace
from compose_plugins.runner import _Writer

import reqrep_helpers as rh
from reqrep_helpers import LIVENESS_S, Desk, TOwner, VERB
from test_reqrep_child_crashes_and_floods import FLOOD, frame, now_body
from wave2_helpers import wait_for


class Peak:
    """Samples this process's RSS every 10 ms in a thread."""

    def __init__(self):
        self.proc = psutil.Process()
        gc.collect()
        self.start = self.proc.memory_info().rss
        self.peak = self.start
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def _run(self):
        while not self._stop.is_set():
            self.peak = max(self.peak, self.proc.memory_info().rss)
            time.sleep(0.01)

    def stop(self):
        self._stop.set()
        self._t.join()
        gc.collect()
        return self.start, self.peak, self.proc.memory_info().rss


def _flood_desk(tmp_path, domains):
    d = Desk(tmp_path)
    import collections
    d.collector.seen = collections.deque(maxlen=10)
    d.collector.heard = collections.deque(maxlen=10)
    old = rh.PLUGIN
    try:
        rh.PLUGIN = FLOOD
        for dom in domains:
            d.add(dom, {"asks": ["other_verb"]})      # a reply namespace, no grant for VERB
    finally:
        rh.PLUGIN = old
    d.pm.register_owner(TOwner())
    return d


@pytest.mark.parametrize("children", [1, 2])
def test_flood_peak_rss(tmp_path, children):
    """No field a sender writes makes the host hold more without bound, and a fuzz run grows the
    process by at most 192 MiB (CFG-REQREP-DEFAULTS). Each flooding child sends 300,000 refused requests
    and reads nothing; each must be ended as stuck, and the host's PEAK growth is recorded."""
    domains = [f"flood{i}" for i in range(children)]
    d = _flood_desk(tmp_path, domains)
    tpl = frame(request_namespace(VERB), now_body("QQIDQQ")).decode()
    writers = {dom: d.pm.running(dom)._writer for dom in domains}
    most = {dom: 0 for dom in domains}
    peak = Peak()
    t = time.monotonic()
    for dom in domains:
        d.do(dom, wait=False, flood=tpl, n=300000)

    def ended():
        for dom in domains:
            most[dom] = max(most[dom], writers[dom]._owed[1])
        return all(d.pm.status(dom).startswith("failed") for dom in domains)
    assert wait_for(ended, 600), {dom: d.pm.status(dom) for dom in domains}
    took = time.monotonic() - t
    d.settle()
    start, top, end = peak.stop()
    statuses = {dom: d.pm.status(dom) for dom in domains}
    refused = d.pm.counts()["not-allowed"]
    d.close()
    grew = (top - start) / 2**20
    print(f"\n{children} flooding child(ren): {refused} refused in {took:.1f}s; owed bytes most "
          f"{most}; RSS start {start / 2**20:.0f} MiB, PEAK {top / 2**20:.0f} MiB "
          f"(+{grew:.0f}), end {end / 2**20:.0f} MiB; {statuses}")
    assert all(s.startswith("failed(link broken: stuck:") for s in statuses.values()), statuses
    assert all(m <= writers[dom].byte_limit for dom, m in most.items()), most
    if children == 1:
        assert grew <= 192, f"host PEAK grew {grew:.0f} MiB (the bound: 192)"


# ---- the writer, at unit level -------------------------------------------------------------- #
def _pair(byte_limit, limit=1000):
    a, b = socket.socketpair()
    a.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
    broken = []
    w = _Writer(a, [], limit, 300.0, broken.append)
    w.byte_limit = byte_limit
    return a, b, w, broken


def _drain(sock, got):
    buf = b""
    sock.settimeout(5)
    try:
        while True:
            chunk = sock.recv(1 << 16)
            if not chunk:
                return
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                got.append(line)
    except OSError:
        return


def test_reading_a_one_big_ending_behind_waiting_states_is_delivered():
    """The rule 'one ending larger than queue_bytes enters an EMPTY queue'. With 0.6 STATEs
    waiting and no other ending owed, a 40 KB ending at queue_bytes 16,384 is delivered and the
    link is not stuck (the point of the limit: a child that reads is not ended). Control: a second ending
    owed while the first waits, their bytes past queue_bytes, ends the link as stuck."""
    a, b, w, broken = _pair(16384)
    w.start()
    assert w.put(None, b"E" * 300000 + b"\n")            # 0.6 lets one line into an empty queue
    assert wait_for(lambda: not w._waits, LIVENESS_S)       # the writer is held writing it
    for i in range(3):                                      # 0.6 STATEs wait behind it
        w.put(f"s/{i}", b'{"S":"' + b"s" * 200 + b'"}\n')
    waiting_before = (w._bytes, list(w._owed))
    w.put_command(b"A" * 40000 + b"\n", None, True)
    stuck_after_one = w._stuck
    got = []
    _drain_t = threading.Thread(target=_drain, args=(b, got), daemon=True)
    _drain_t.start()
    assert wait_for(lambda: len(got) == 5, LIVENESS_S), len(got)
    print(f"\nbefore the ending: bytes waiting {waiting_before[0]}, owed {waiting_before[1]}; "
          f"stuck {stuck_after_one}; lines read {len(got)}")
    w.close()
    a.close()
    b.close()
    assert stuck_after_one is None and not broken, (stuck_after_one, broken)
    # control: two owed endings, the reader paused
    a, b, w, broken = _pair(16384)
    w.start()
    assert w.put(None, b"E" * 300000 + b"\n")
    assert wait_for(lambda: not w._waits, LIVENESS_S)       # the writer is held writing it
    w.put_command(b"B" * 40000 + b"\n", None, True)       # owed, waits
    assert w._stuck is None
    w.put_command(b"C" * 200 + b"\n", None, True)         # a second owed: past queue_bytes
    stuck = w._stuck
    w.close()
    a.close()
    b.close()
    assert stuck is not None and "pass queue_bytes 16384" in stuck, stuck


def test_one_link_can_hold_states_at_twice_queue_bytes_plus_owed_endings_at_queue_bytes():
    """Measurement of the bound per link. A reader that reads nothing; STATEs of new names up
    to the 0.6 bound (twice queue_bytes), then owed endings. Records the bytes one link holds
    before it is stuck."""
    a, b, w, broken = _pair(100_000)
    w.start()
    assert w.put(None, b"E" * 600000 + b"\n")
    assert wait_for(lambda: not w._waits, LIVENESS_S)       # the writer is held writing it
    i = 0
    while w._bytes < 2 * w.byte_limit - 300 and i < 10_000:
        w.put(f"s/{i}", b'{"S":"' + b"s" * 200 + b'"}\n')
        i += 1
    states = w._bytes
    owed = 0
    while w._stuck is None and owed < 2_000:
        w.put_command(b"E" * 500 + b"\n", None, True)
        owed += 1
    held = states + w._owed[1] if w._stuck is None else None
    peak = states + (owed - 1) * 501
    print(f"\nqueue_bytes 100,000: STATE bytes {states}; owed endings taken before stuck "
          f"{owed - 1} ({(owed - 1) * 501} bytes); peak held {peak} = {peak / w.byte_limit:.2f} x "
          f"queue_bytes; stuck: {w._stuck}")
    w.close()
    a.close()
    b.close()
    assert w._stuck is not None
    assert peak <= 3 * w.byte_limit + 501
