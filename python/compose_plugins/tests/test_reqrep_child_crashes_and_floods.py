"""Layer 1 with REAL child plug-ins: crashes, kills with lines queued and half written, forged
lines, queue pressure, line weights, compatibility, leaks, and a flood from a child that does not
read. Expectations come from the specification; the suite's Desk and test plug-in are used for mechanics.

These tests were written from the spec's text, apart from the code. The fixtures folder is found
from the package; the leak test counts only the threads it starts (earlier tests' workers may
still be alive); the EVENT-on-verbs/ test asserts ``verbs-publishes-refused``; the flood test
reads the child's writer DURING the flood and expects the child ended as stuck, and bounds the
OWED BYTES held for the child by queue_bytes, not its lines by queue_limit."""
from __future__ import annotations

import collections
import gc
import json
import os
import shutil
import signal
import threading
import time
from datetime import timedelta
from pathlib import Path

import psutil
import pytest

from composebus.bus import ComposeIOBus
from compose_plugins.requests import json_size, request_namespace, utc_now, utc_text
from compose_plugins.runner import frame_from_message

from reqrep_helpers import (LIVENESS_S, PLUGIN, SCALE, VERB, Desk, TOwner, bounded_by_control,
                            link_round_trip)
from wave2_helpers import wait_for

import compose_plugins

FIX = Path(compose_plugins.__file__).parent / "fixtures"


@pytest.fixture
def desk(tmp_path):
    d = Desk(tmp_path)
    d.collector.seen = collections.deque(maxlen=5000)
    d.collector.heard = collections.deque(maxlen=5000)
    yield d
    d.close()


def now_body(rid, verb=VERB, **more):
    body = {"v": 1, "request_id": rid, "deadline": utc_text(utc_now() + timedelta(seconds=300)),
            "verb": verb, "payload": {}}
    body.update(more)
    return body


def frame(ns, val, src="x", typ="state"):
    return (json.dumps({"ns": ns, "type": typ, "src": src, "ts": 0, "scope": "local", "seq": 0,
                        "val": val}, separators=(",", ":")) + "\n").encode()


def resolved_within(futures, limit):
    """Whether every future is done within ``limit`` seconds: a liveness bound, no more."""
    return wait_for(lambda: all(f.done() for f in futures), limit)


def ended_at_once(futures, start, control):
    """Every future is done (a liveness wait), and the time from ``start`` (the kill) to the last
    of them is bounded by ``control`` (the child link's do round trip, :func:`link_round_trip`: an order
    written to the child and its reply in the child's file; the host's read of the child's death
    and the endings it makes are not in it) and the 1 s these tests promise for "at once"
    (reqrep_helpers, class P)."""
    assert resolved_within(futures, LIVENESS_S)
    bounded_by_control(time.monotonic() - start, control, 1.0, "the endings after the kill")


# --------------------------------------------------------------------------- #
# 1. One ending: an owner crash mid-reply, a child killed with lines queued and half written
# --------------------------------------------------------------------------- #
def test_owner_crash_with_a_half_written_answer(desk, tmp_path):
    desk.pm.wall = desk.clock       # frozen: the ending below cannot come from the request's deadline
    desk.add("owner", {"answers": [VERB]}, mode="block")
    desk.allowed.add(("harness:t", VERB))
    fut = desk.request("p1")
    assert wait_for(lambda: desk.lines("owner", "handle"), 30)
    half = frame("replies/harness/t", {"v": 1, "request_id": "p1", "to": "harness:t",
                                        "verb": VERB, "outcome": "answer",
                                        "payload": {"x": 1}})[:-20]     # no newline
    raw = tmp_path / "half.bin"
    raw.write_bytes(half)
    control = link_round_trip(desk, "owner")      # the link's do round trip: no death read in it
    desk.do("owner", raw=str(raw))
    pid = desk.pid("owner")
    start = time.monotonic()
    os.kill(pid, signal.SIGKILL)
    ended_at_once([fut], start, control)
    out = fut.result()
    assert (out.outcome, out.reason, out.reached) == ("failed", "owner-stopped", True), out
    desk.settle()
    c = desk.pm.counts()
    assert c["failed-taken"] == 1 and c["answered"] == 0, c


def test_an_owner_that_answers_and_dies_ends_the_request_once(desk, tmp_path):
    """An answer written whole and then the owner killed at once: one ending, never two."""
    desk.add("owner", {"answers": [VERB]}, mode="answer")
    desk.allowed.add(("harness:t", VERB))
    outs = []
    for i in range(5):
        f = desk.request(f"a{i}")
        outs.append(f)
    resolved_within(outs, LIVENESS_S)
    os.kill(desk.pid("owner"), signal.SIGKILL)
    resolved_within(outs, LIVENESS_S)
    desk.settle()
    kinds = [f.result().outcome for f in outs]
    c = desk.pm.counts()
    assert c["answered"] + c["failed-taken"] + c["not-delivered"] == 5, (c, kinds)


def _ticket_states(desk):
    return {k[1]: p.ticket.state for k, p in desk.pm._pending.items()}


def _laid_out(desk):
    """The three small lines written, the first big one being written, the last one queued."""
    s = _ticket_states(desk)
    return ([s.get(f"s{i}") for i in range(3)] == ["written"] * 3
            and s.get("b0") == "writing" and s.get("b3") == "queued")


def test_child_killed_with_lines_written_half_written_and_queued(desk):
    desk.pm.wall = desk.clock       # frozen: the endings below cannot come from a deadline
    desk.add("owner", {"answers": [VERB]}, mode="silent")
    desk.allowed.add(("harness:t", VERB))
    control = link_round_trip(desk, "owner")      # the link's do round trip, before the hang
    desk.hang("owner")
    small = [desk.request(f"s{i}") for i in range(3)]
    big = [desk.request(f"b{i}", payload={"blob": "x" * 65000}) for i in range(4)]
    desk.settle()
    wait_for(lambda: _laid_out(desk), LIVENESS_S)
    states = _ticket_states(desk)
    print("ticket states before the kill:", states)
    assert [states[f"s{i}"] for i in range(3)] == ["written"] * 3, states
    assert states["b0"] == "writing" and states["b3"] == "queued", states
    start = time.monotonic()
    os.kill(desk.pid("owner"), signal.SIGKILL)
    ended_at_once(small + big, start, control)
    got = {f.result().request_id: (f.result().outcome, f.result().reason) for f in small + big}
    print("endings:", got)
    want = {"s0": ("failed", "owner-stopped"), "s1": ("failed", "owner-stopped"),
            "s2": ("failed", "owner-stopped"), "b0": ("failed", "owner-stopped")}
    for rid, w in want.items():
        assert got[rid] == w, (rid, got)
    for rid in ("b2", "b3"):
        assert got[rid] == ("refusal", "not-delivered"), got
    desk.settle()
    c = desk.pm.counts()
    assert c["failed-taken"] + c["not-delivered"] == 7 and c["timeout-taken"] == 0, c


# --------------------------------------------------------------------------- #
# 2. Stamps from a child line
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("extra, want", [
    ({"stamped_by": "plugin:printer"}, "unstamped"),
    ({"stamped_by": "plugin:asker"}, "unstamped"),              # its own, true
    ({"stamped_by": None}, "unstamped"),
    ({"bus_id": "test"}, "unstamped"),
    ({"reply_to": "replies/plugin/printer"}, "unstamped"),
    ({"Stamped_by": "plugin:printer"}, "answer"),               # an unknown field
])
def test_child_request_with_forged_stamp_fields(desk, extra, want):
    owner = TOwner()
    desk.pm.register_owner(owner)
    desk.add("asker", {"asks": [VERB]})
    desk.do("asker", say=[[request_namespace(VERB), now_body("f1", **extra)]])
    assert wait_for(lambda: [x for x in desk.lines("asker", "saw")
                             if x[1] == "replies/plugin/asker"], LIVENESS_S), desk.lines("asker")
    saw = [x for x in desk.lines("asker", "saw") if x[1] == "replies/plugin/asker"]
    time.sleep(0.3)
    saw = [x for x in desk.lines("asker", "saw") if x[1] == "replies/plugin/asker"]
    assert len(saw) == 1, saw
    assert saw[0][3] == ("answer" if want == "answer" else "refusal")
    if want == "answer":
        assert owner.handled[0].stamped_by == "plugin:asker"
    else:
        assert owner.handled == []
        assert desk.pm.counts()["unstamped"] == 1


def test_child_raw_frames_forged_src_and_event_type(desk, tmp_path):
    owner = TOwner()
    desk.pm.register_owner(owner)
    desk.add("asker", {"asks": [VERB]})
    scratch = ComposeIOBus(bus_id="scratch")
    got = []
    scratch.on_message(got.append)
    scratch.publish_event(request_namespace(VERB), "request", now_body("ev1"), source="x")
    ev = frame_from_message(got[-1])
    st = frame(request_namespace(VERB), now_body("src1"), src="plugin:printer")
    raw = tmp_path / "raw.bin"
    raw.write_bytes(ev + st)
    before = desk.pm.link_counts("asker")["publishes_refused"]
    desk.do("asker", raw=str(raw))
    assert wait_for(lambda: owner.handled, LIVENESS_S)
    time.sleep(0.3)
    assert [r.request_id for r in owner.handled] == ["src1"]
    assert owner.handled[0].stamped_by == "plugin:asker"        # the frame's src is not read
    assert desk.pm.link_counts("asker")["publishes_refused"] == before + 1
    print("EVENT on verbs/: verbs-publishes-refused =", desk.pm.counts()["verbs-publishes-refused"])
    assert desk.pm.counts()["verbs-publishes-refused"] == 1, desk.pm.counts()


# --------------------------------------------------------------------------- #
# 3. Never dropped, and the line weights
# --------------------------------------------------------------------------- #
def test_request_lines_survive_queue_pressure(tmp_path):
    d = Desk(tmp_path, queue_limit=5, queue_bytes=4096)
    try:
        d.add("owner", {"answers": [VERB]}, mode="answer")
        d.allowed.add(("harness:t", VERB))
        d.hang("owner")
        futs = []
        for i in range(600):
            d.bus.publish_event("plugins/owner/job", "job", {"i": i, "pad": "y" * 200},
                                source="test")
            if i % 20 == 0:
                futs.append(d.request(f"q{i:04d}"))
        d.settle()
        counts = d.pm.link_counts("owner")
        print("link counts under pressure:", counts, "commands waiting:",
              d.pm.running("owner")._writer._commands)
        assert counts["events_dropped"] > 0
        os.kill(d.pid("owner"), signal.SIGCONT)
        assert resolved_within(futs, LIVENESS_S)
        outs = [f.result() for f in futs]
        assert all(o.outcome == "answer" for o in outs), [(o.request_id, o.outcome) for o in outs]
        order = [x[1] for x in d.lines("owner", "handle")]
        assert order == sorted(order) and len(order) == len(futs), order
    finally:
        d.close()


def _padded(rid, size):
    body = now_body(rid, pad="")
    body["pad"] = "x" * (size - json_size(body))
    assert json_size(body) == size
    return body


def test_child_request_of_256_kib_and_one_over(desk):
    owner = TOwner()
    desk.pm.register_owner(owner)
    desk.add("asker", {"asks": [VERB]})
    desk.do("asker", say=[[request_namespace(VERB), _padded("w1", 256 * 1024)]])
    assert wait_for(lambda: owner.handled, LIVENESS_S), desk.pm.counts()
    c0 = desk.pm.counts()
    desk.do("asker", say=[[request_namespace(VERB), _padded("w2", 256 * 1024 + 1)]])
    assert wait_for(lambda: desk.pm.counts()["no-reply"] == c0["no-reply"] + 1, LIVENESS_S), \
        desk.pm.counts()
    time.sleep(0.3)
    assert [r.request_id for r in owner.handled] == ["w1"]
    saw = [x[2] for x in desk.lines("asker", "saw") if x[1] == "replies/plugin/asker"]
    assert saw == ["w1"], saw


def test_prescan_still_runs_first_on_a_request_line(desk):
    """The 0.6 prescan refuses a request line of under 256 KiB that holds more
    than 65,536 structural bytes. Recorded."""
    owner = TOwner()
    desk.pm.register_owner(owner)
    desk.add("asker", {"asks": [VERB]})
    body = now_body("ps1", pad=[0] * 70000)
    print("structural-heavy line size:", json_size(body))
    before = desk.pm.link_counts("asker")["publishes_refused"]
    desk.do("asker", say=[[request_namespace(VERB), body]])
    assert wait_for(lambda: desk.pm.link_counts("asker")["publishes_refused"] == before + 1, LIVENESS_S)
    time.sleep(0.3)
    assert owner.handled == []


# --------------------------------------------------------------------------- #
# 4. Compatibility: an existing example plug-in of contract 0.1
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("level", ["subprocess", "inprocess"])
def test_hello_world_of_contract_0_1_runs_unchanged(tmp_path, level):
    src = tmp_path / "hello_world_v2"
    shutil.copytree(FIX / "hello_world_v2", src)
    m = json.loads((src / "manifest.json").read_text())
    m["hosts"]["testhost"] = {}
    (src / "manifest.json").write_text(json.dumps(m, indent=2) + "\n")
    d = Desk(tmp_path / "d", level=level)
    try:
        d.install(src)
        assert d.pm.enable("hello_world", operator="op") == "running", d.pm.status("hello_world")
        pongs = []
        d.bus.subscribe_events("plugins/hello_world/pong", lambda *a: pongs.append(a))
        for _ in range(3):
            d.bus.publish_event("plugins/hello_world/ping", "ping", {}, source="test")
            time.sleep(0.2)
        assert wait_for(lambda: len(pongs) >= 3, LIVENESS_S), pongs
        run = d.pm.running("hello_world")
        assert getattr(run, "reply_to", None) is None
        assert "request_link" not in (getattr(run, "given", {}) or {})
        assert not list(d.collector.seen)
        assert d.pm._thread is None, "a host that never used requests started its thread"
        assert d.pm.counts() == dict.fromkeys(d.pm.counts(), 0)
    finally:
        d.close()


# --------------------------------------------------------------------------- #
# 5. Threads, descriptors, processes: 200 requests and 20 PluginManager cycles
# --------------------------------------------------------------------------- #
def test_plugin_manager_cycles_leak_nothing(tmp_path):
    # only threads that this test starts count: in the whole suite, workers of earlier
    # tests (a TOwner in mode "block" waits up to 60 s) may still be alive when it begins
    before = set(threading.enumerate())
    proc = psutil.Process()
    gc.collect()
    fds0, th0 = proc.num_fds(), threading.active_count()
    kids0 = {p.pid for p in proc.children(recursive=True)}
    for cycle in range(8 * SCALE):      # a descriptor or thread left by a cycle: 8 over the bound
        d = Desk(tmp_path / f"c{cycle}")
        d.add("owner", {"answers": [VERB]}, mode="answer")
        d.allowed.add(("harness:t", VERB))
        n = 200 if cycle == 0 else 5
        futs = [d.request(f"r{i}") for i in range(n)]
        assert resolved_within(futs, 60)
        assert all(f.result().outcome == "answer" for f in futs)
        assert len([t for t in threading.enumerate()
                    if t.name.startswith("request-dispatch-") and t not in before]) == 1
        d.close()
    gc.collect()

    def leftovers():
        kids = {p.pid for p in proc.children(recursive=True) if p.is_running()
                and p.status() != psutil.STATUS_ZOMBIE}
        left = [t.name for t in threading.enumerate() if t.name.startswith(("request-dispatch",
                                                                              "owner-"))
                and t not in before]
        return left, kids

    wait_for(lambda: leftovers() == ([], kids0) and proc.num_fds() <= fds0 + 2
             and threading.active_count() <= th0, LIVENESS_S)     # what the cycles left ends
    fds1, th1 = proc.num_fds(), threading.active_count()
    left, kids1 = leftovers()
    print("fds", fds0, "->", fds1, "threads", th0, "->", th1, "children", kids1 - kids0,
          "left", left)
    assert left == [] and (kids1 - kids0) == set()
    assert fds1 <= fds0 + 2 and th1 <= th0


# --------------------------------------------------------------------------- #
# A child that writes refused requests and does not read
# --------------------------------------------------------------------------- #
FLOOD = PLUGIN.replace(
    "    def _on(self, msg):\n",
    "    def _on(self, msg):\n"
    "        if msg.source == '_host' and msg.namespace.startswith('replies/'):\n"
    "            time.sleep(10 ** 6)          # the child stops reading its link\n"
    "        if msg.source in ('_host', 'test') and msg.namespace == DO and 'flood' in msg.data:\n"
    "            threading.Thread(target=self._flood, args=(dict(msg.data),), daemon=True).start()\n"
    "            return\n"
).replace(
    "    def stop(self):\n",
    "    def _flood(self, order):\n"
    "        tpl = order['flood']\n"
    "        chunk = []\n"
    "        for i in range(order['n']):\n"
    "            chunk.append(tpl.replace('QQIDQQ', 'f%d' % i))\n"
    "            if len(chunk) == 500:\n"
    "                write_raw(''.join(chunk).encode())\n"
    "                chunk = []\n"
    "        if chunk:\n"
    "            write_raw(''.join(chunk).encode())\n"
    "        self._write('flooded')\n"
    "\n"
    "    def stop(self):\n")


def test_flood_of_refused_requests_from_a_child_that_does_not_read(tmp_path):
    """REQ-REQREP-FIELD-BOUNDS: 'A buggy sender cannot make the host hold more ...
    without bound'; growth of the process in a fuzz run at most 192 MiB."""
    import reqrep_helpers as rh
    d = Desk(tmp_path)
    d.collector.seen = collections.deque(maxlen=10)
    d.collector.heard = collections.deque(maxlen=10)
    old = rh.PLUGIN
    try:
        rh.PLUGIN = FLOOD
        d.add("asker", {"asks": ["other_verb"]})     # a reply namespace, no grant for VERB
    finally:
        rh.PLUGIN = old
    owner = TOwner()
    d.pm.register_owner(owner)
    tpl = frame(request_namespace(VERB), now_body("QQIDQQ")).decode()
    proc = psutil.Process()
    gc.collect()
    rss0 = proc.memory_info().rss
    n = int(os.environ.get("REQREP_FLOOD_REQUESTS", "300000"))
    writer = d.pm.running("asker")._writer
    seen = {"most": 0, "bytes": 0, "status": ""}

    def ended() -> bool:
        seen["most"] = max(seen["most"], len(writer._waits))     # lines held for this child
        seen["bytes"] = max(seen["bytes"], writer._owed[1])      # owed bytes held for it
        seen["status"] = d.pm.status("asker")
        return seen["status"].startswith("failed") or d.pm.counts()["not-allowed"] >= n
    d.do("asker", wait=False, flood=tpl, n=n)
    t = time.monotonic()
    assert wait_for(ended, 600), d.pm.counts()
    d.settle()
    gc.collect()
    rss1 = proc.memory_info().rss
    print(f"flood: {d.pm.counts()['not-allowed']} of {n} refused requests in "
          f"{time.monotonic() - t:.1f}s; most lines held in the child's writer: {seen['most']} "
          f"({seen['bytes']} owed bytes); "
          f"host RSS {rss0 / 2**20:.0f} -> {rss1 / 2**20:.0f} MiB; status {seen['status']}")
    grew = (rss1 - rss0) / 2**20
    d.close()
    # owed endings are bounded by queue_bytes, never by queue_limit
    assert seen["bytes"] <= writer.byte_limit, f"{seen['bytes']} owed bytes held for one child"
    assert grew <= 192, f"host grew {grew:.0f} MiB"
    # past its link limits the child is ended as stuck (PHOST-R-STUCK)
    assert seen["status"].startswith("failed(link broken: stuck:"), seen["status"]
