"""A slow hook and statuses that keep arriving: does the caller that became teller return?"""
import threading, time, itertools
from common import *


def test_teller_returns(tmp_path):
    desk = desk_(tmp_path, mode="silent")
    run = desk.pm.running("owner")
    run._stop.set(); time.sleep(run.poll_s + .3)
    c = itertools.count()
    run.instance.health_reason = lambda: f"n{next(c)}"
    heard = []
    def hook(d, s):
        time.sleep(.05); heard.append(s)
    desk.host.publish_status = hook
    first = threading.Thread(target=desk.pm.tick, daemon=True); first.start(); time.sleep(.01)
    stop = time.time() + 8
    def more():
        while time.time() < stop:
            desk.pm.tick(); time.sleep(.01)
    m = threading.Thread(target=more); m.start(); m.join()
    alive = first.is_alive()
    t = getattr(desk.pm, "_tellers", {}).get("owner") or getattr(run, "_teller", None)
    print(f"\nCAPTIVE: after 8 s of changes the first tick() caller has returned: {not alive}; told {len(heard)}; backlog {len(t._waiting) if t else None}")
    first.join(120); desk.host.publish_status = lambda d, s: None; desk.close()
