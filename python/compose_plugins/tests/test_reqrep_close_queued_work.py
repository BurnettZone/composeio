"""Tests for two planted faults that the rest of the suite did not catch: the owner's worker left
running after close(), and an answer queued before an off-thread close() thrown away."""
from __future__ import annotations

import threading
import time

from reqrep_helpers import LIVENESS_S, LONG, VERB
from wave2_helpers import wait_for

from test_reqrep_close_from_callbacks import Rig


def test_close_on_the_dispatch_thread_runs_no_stale_request_afterwards():
    """close() stops the owner's worker; nothing runs after it."""
    r = Rig()
    r.owner.mode = "block"
    for i in range(3):
        r.ask(f"p{i}")
    assert wait_for(lambda: len(r.owner.handled) == 1, LONG)
    r.ask("c", "no_such_verb", "harness:c").add_done_callback(r.close_now)
    assert r.closed.wait(LIVENESS_S)
    r.owner.release.set()
    time.sleep(0.5)
    assert len(r.owner.handled) == 1, [q.request_id for q in r.owner.handled]


def test_an_answer_queued_before_an_off_thread_close_is_delivered():
    """An answer that arrived before close() was called from another thread is not thrown away."""
    r = Rig()
    r.ask("x")
    assert wait_for(lambda: len(r.owner.handled) == 1, LONG)
    inside, go = threading.Event(), threading.Event()
    r.ask("c", "no_such_verb", "harness:c").add_done_callback(
        lambda _f: (inside.set(), go.wait(LONG)))
    assert inside.wait(LONG)
    req = r.owner.handled[0]
    pub = threading.Thread(target=r.owner._link.publish, args=(req.reply_to, {
        "v": 1, "request_id": req.request_id, "to": req.stamped_by, "verb": VERB,
        "outcome": "answer", "payload": {"ok": 1}}))
    pub.start()
    pub.join(5)
    closer = threading.Thread(target=r.host.close, daemon=True)
    closer.start()
    assert wait_for(lambda: r.host._closed, LIVENESS_S)
    go.set()
    closer.join(15)
    r.owner.release.set()
    assert r.futs["x"].result(LIVENESS_S).outcome == "answer", r.futs["x"].result(LIVENESS_S)
