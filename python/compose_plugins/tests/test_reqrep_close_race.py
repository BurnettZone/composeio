"""A race, widened so it can be seen: close() after a give-up join, against a dispatch thread that
ends a request at the same instant, where two set_results on one future could race. The window is
the gap between the dispatch thread reading ``self._pending`` in ``_end`` and deleting from it. This
test WIDENS that gap with a dict subclass whose delete sleeps on the dispatch thread (an injected
delay, white box), and uses one legitimate slow done-callback (user code, which close() runs on its
own thread). It asks what happens when the window is hit, not how often it is hit.

Expectation (API-REQREP-LIBRARY `future`: EVERY outcome resolves it, and no future is ever left
pending): close() returns, and every future resolves once."""
from __future__ import annotations

import threading
import time
from datetime import timedelta

from composebus.bus import ComposeIOBus
from compose_plugins.reqhost import RequestHost
from compose_plugins.requests import to_ms, utc_now

from reqrep_helpers import LONG, VERB, TOwner
from wave2_helpers import wait_for


class SlowDelete(dict):
    """The pending table, with its delete held 1 s on the dispatch thread once ``armed``."""
    armed = False
    host = None

    def __delitem__(self, key):
        if self.armed and threading.current_thread() is self.host._thread:
            time.sleep(1.0)
        super().__delitem__(key)


def test_close_race_widened_what_a_hit_does():
    host = RequestHost(ComposeIOBus(bus_id="bus-main"), name="main")
    host.set_may_ask(2, lambda s, v, verified: True)
    table = SlowDelete()
    table.host = host
    host._pending = table
    entered = threading.Event()

    def hook(stamp, verb, verified):
        if stamp == "harness:slow":
            entered.set()
            time.sleep(4.9)                   # the job ends just before close() gives up at 5 s
        return True
    host.set_may_ask(3, hook)
    owner = TOwner(mode="hang")
    host.register_owner(owner)
    deadline = to_ms(utc_now() + timedelta(seconds=60))
    x = host.request("harness:a", VERB, {}, request_id="x", deadline=deadline)
    assert wait_for(lambda: len(owner.handled) == 1, LONG)
    ys = [host.request("harness:a", VERB, {}, request_id=f"y{i}", deadline=deadline)
          for i in range(3)]
    ys[0].add_done_callback(lambda _f: time.sleep(1.0))   # user code; close() runs it
    host._call(lambda: None)
    assert len(host._pending) == 4
    host.request("harness:slow", "other_verb", {}, request_id="slow", deadline=deadline)
    assert entered.wait(LONG)
    req = owner.handled[0]
    owner._link.publish(req.reply_to, {"v": 1, "request_id": req.request_id,
                                       "to": req.stamped_by, "verb": VERB, "outcome": "answer",
                                       "payload": {"ok": True}})          # X's answer, in time
    table.armed = True
    time.sleep(0.1)
    raised = None
    try:
        host.close()
    except Exception as exc:                  # noqa: BLE001
        raised = exc
    time.sleep(2.0)
    owner.release.set()
    states = {"x": x.done(), **{f"y{i}": y.done() for i, y in enumerate(ys)}}
    print(f"\nclose raised {raised!r}; futures done {states}")
    assert raised is None, f"close() raised {raised!r}; futures done: {states}"
    assert all(states.values()), states
