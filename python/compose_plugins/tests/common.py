import faulthandler, re, sys, threading, time, random
from datetime import timedelta
from reqrep_helpers import LONG, VERB, Desk
from reqrep_helpers import LIVENESS_S, inside_hold, quiet_probes  # noqa: F401  (taken by the tests' star import)
from wave2_helpers import wait_for


def desk_(tmp_path, level="inprocess", mode="silent"):
    d = Desk(tmp_path, level=level)
    d.add("owner", {"answers": [VERB]}, mode=mode)
    d.allowed.add(("harness:t", VERB))
    return d


class Hook:
    """The host's publish_status: records (status, run generation at entry) and overlap."""
    def __init__(self, desk, extra=None):
        self.desk, self.extra = desk, extra
        self.heard, self.overlaps, self.inside = [], 0, 0
        self.lock = threading.Lock()
        self.real = desk.host.publish_status
        desk.host.publish_status = self
    def __call__(self, domain, status):
        with self.lock:
            self.inside += 1
            if self.inside > 1:
                self.overlaps += 1
        try:
            self.heard.append(status)
            if self.extra:
                self.extra(domain, status)
            time.sleep(0)
        finally:
            with self.lock:
                self.inside -= 1


def quiet(desk):
    time.sleep(.3)
    for t in getattr(desk.pm, "_tellers", {}).values():
        assert wait_for(lambda: not t._telling, 30)
    desk.settle()


def watchdog(s=200):
    faulthandler.dump_traceback_later(s, exit=True, file=sys.__stderr__)
