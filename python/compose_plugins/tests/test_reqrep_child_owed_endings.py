"""REAL child plug-ins on the stuck-on-owed-endings path. A child
that reads (slowly) must not be ended; a child that stops reading must end as stuck with host
memory bounded; a stuck child that also owns a verb must end its requests at once.

The many-asks test asserts at queue_limit 10 too: owed endings never count in queue_limit, so a
reading child is never ended for their number."""
from __future__ import annotations

import collections
import time

import psutil
import pytest

import reqrep_helpers as rh
from compose_plugins.requests import Owner, request_namespace
from reqrep_helpers import LIVENESS_S, PLUGIN, VERB, Desk, TOwner, bounded_by_control, link_round_trip
from test_reqrep_child_crashes_and_floods import FLOOD, frame, now_body
from wave2_helpers import wait_for

SLOW = PLUGIN.replace(
    "    def _on(self, msg):\n",
    "    def _on(self, msg):\n"
    "        if self.config.mode == 'slow' and msg.source == '_host' and "
    "msg.namespace.startswith('replies/'):\n"
    "            time.sleep(0.01)             # reads, but slower than it asks\n"
).replace(
    "    def _do(self, order):\n",
    "    def _do(self, order):\n"
    "        if 'burst' in order:\n"
    "            b = order['burst']\n"
    "            def one(t):\n"
    "                for i in range(b['per']):\n"
    "                    o = self.asker.ask(b['verb'], {}, within_s=b['within_s'])\n"
    "                    self._write('burst', t, i, o.outcome, o.reason)\n"
    "            ts = [threading.Thread(target=one, args=(t,), daemon=True) "
    "for t in range(b['threads'])]\n"
    "            for t in ts:\n"
    "                t.start()\n"
    "            for t in ts:\n"
    "                t.join()\n"
    "            self._write('done', order.get('tag'))\n"
    "            return\n")


def add_with(desk, plugin, domain, verbs, **kw):
    old = rh.PLUGIN
    try:
        rh.PLUGIN = plugin
        return desk.add(domain, verbs, **kw)
    finally:
        rh.PLUGIN = old


class BigOwner(Owner):
    verb = VERB

    def handle(self, request):
        return {"blob": "x" * 40000}            # an answer under the 64 KiB payload bound


@pytest.fixture
def closing():
    desks = []
    yield desks.append
    for d in desks:
        d.close()


@pytest.mark.parametrize("queue_bytes", [16384, None])
def test_reading_child_with_small_queue_bytes_gets_a_40k_answer(tmp_path, closing, queue_bytes):
    """Operator's queue_bytes 16,384 (any value of 1 or more is allowed). The child asks once and
    reads. Its one ending (about 40 KB) waits alone. Expected: an answer, the child running.
    queue_bytes None (the default, 64 MiB) is this test's control: the same child and owner."""
    d = Desk(tmp_path, **({} if queue_bytes is None else {"queue_bytes": queue_bytes}))
    closing(d)
    add_with(d, SLOW, "asker", {"asks": [VERB]}, mode="")
    d.pm.register_owner(BigOwner())
    tag = d.do("asker", wait=False, ask={"verb": VERB, "payload": {}, "within_s": 20})
    wait_for(lambda: [x for x in d.lines("asker", "outcome") if x[1] == tag]
             or d.pm.status("asker").startswith("failed"), 30)
    status = d.pm.status("asker")
    got = [x for x in d.lines("asker", "outcome") if x[1] == tag]
    print(f"status {status}; outcome {got[0][2:4] if got else None}")
    assert status == "running", f"a child that reads was ended: {status}"
    assert got and got[0][2] == "answer", got


@pytest.mark.parametrize("queue_limit", [1000, 10])
def test_slow_reading_child_with_many_asks(tmp_path, closing, queue_limit):
    """A child that reads, 10 ms per ending, while 40 threads ask 10 times each of an in-process
    owner that answers at once: it asks faster than it reads. At the default queue_limit (1000)
    it must never be ended, nor at 10 (queue_limit does not count owed endings)."""
    d = Desk(tmp_path, queue_limit=queue_limit)
    closing(d)
    add_with(d, SLOW, "asker", {"asks": [VERB]}, mode="slow")
    owner = TOwner()
    d.pm.register_owner(owner)
    writer = d.pm.running("asker")._writer
    most = {"owed": 0}

    def finished():
        most["owed"] = max(most["owed"], writer._owed[0])
        return len(d.lines("asker", "burst")) >= 400 or d.pm.status("asker").startswith("failed")
    t = time.monotonic()
    d.do("asker", wait=False, burst={"verb": VERB, "threads": 40, "per": 10, "within_s": 30})
    wait_for(finished, 120)
    status = d.pm.status("asker")
    kinds = collections.Counter((x[3], x[4]) for x in d.lines("asker", "burst"))
    print(f"queue_limit {queue_limit}: {sum(kinds.values())} outcomes {dict(kinds)} in "
          f"{time.monotonic() - t:.1f}s; most owed waiting {most['owed']}; status {status}")
    assert status == "running", status
    assert kinds == {("answer", None): 400}, kinds


def test_stuck_child_that_also_owns_a_verb_ends_its_requests_at_once(tmp_path, closing):
    """The child owns VERB (its handler blocks) and floods refused requests without reading.
    When it is ended as stuck, the requests it took end failed(owner-stopped) and those not
    written end not-delivered, within 1 s of the end (bounded by the control, the child link's
    round trip before the flood), none at its 300 s deadline (the host's clock is frozen, so none
    could be). Host RSS grows by no more than 192 MiB."""
    d = Desk(tmp_path)
    closing(d)
    d.pm.wall = d.clock             # frozen: the endings below cannot come from the 300 s deadline
    d.collector.seen = collections.deque(maxlen=10)
    d.collector.heard = collections.deque(maxlen=10)
    add_with(d, FLOOD, "both", {"answers": [VERB], "asks": ["other_verb"]}, mode="block")
    d.allowed.add(("harness:t", VERB))
    futs = [d.request(f"o{i}") for i in range(3)]
    assert wait_for(lambda: d.lines("both", "handle"), LIVENESS_S)
    control = link_round_trip(d, "both")    # the link's do round trip: no stuck end read in it
    proc = psutil.Process()
    rss0 = proc.memory_info().rss
    tpl = frame(request_namespace(VERB), now_body("QQIDQQ")).decode()
    d.do("both", wait=False, flood=tpl, n=200000)
    assert wait_for(lambda: d.pm.status("both").startswith("failed"), 120), d.pm.status("both")
    t_end = time.monotonic()
    status = d.pm.status("both")
    wait_for(lambda: all(f.done() for f in futs), LIVENESS_S)
    took = time.monotonic() - t_end
    outs = [(f.result(0).outcome, f.result(0).reason) if f.done() else None for f in futs]
    rss1 = proc.memory_info().rss
    print(f"status {status}; endings {outs} within {took:.2f}s of the end (control "
          f"{control:.3f}s); host RSS "
          f"{rss0 / 2**20:.0f} -> {rss1 / 2**20:.0f} MiB")
    assert status.startswith("failed(link broken: stuck:"), status
    assert all(o in {("failed", "owner-stopped"), ("refusal", "not-delivered")} for o in outs), outs
    assert outs[0] == ("failed", "owner-stopped"), outs
    bounded_by_control(took, control, 1.0, "the endings after the stuck end")   # "within 1 s"
    assert (rss1 - rss0) / 2**20 <= 192
