"""The hook is told by the child's READER thread (the child's own statuses)."""
import json, os, signal, threading, time
import pytest
from datetime import timedelta
from common import *


def frame(tmp_path, name, obj):
    p = tmp_path / name
    p.write_bytes(json.dumps(obj).encode() + b"\n")
    return str(p)


def slow_on(desk, prefix, secs, raise_=False, go=None):
    """A hook slow on ``prefix``: for ``secs``, or, with ``go``, until the test sets it."""
    entered, seen = threading.Event(), []
    def hook(domain, status):
        seen.append((status[:45], threading.current_thread().name))
        if status.startswith(prefix):
            entered.set()
            if go is not None:
                go.wait(2 * LIVENESS_S)
            else:
                time.sleep(secs)
            if raise_:
                raise RuntimeError("hook raised")
    desk.host.publish_status = hook
    return entered, seen


def test_slow_reader_hook_then_child_killed(tmp_path):
    desk = desk_(tmp_path, level="subprocess", mode="silent")
    f = desk.request("p", deadline=desk.pm.wall() + timedelta(seconds=60))
    assert wait_for(lambda: desk.lines("owner", "handle"), 30)
    go = threading.Event()
    entered, seen = slow_on(desk, "degraded", 0, go=go)
    run = desk.pm.running("owner")
    desk.do("owner", wait=False, raw=frame(tmp_path, "d", {"_ctl": "degraded", "reason": "a"}))
    assert entered.wait(30)
    os.kill(run.pid, signal.SIGKILL)
    t0 = time.time()
    # recorded while the hook still holds (it is let go below): the order, not a time
    wait_for(lambda: desk.pm.status("owner").startswith("failed") and f.done(), LIVENESS_S)
    st, done = desk.pm.status("owner"), f.done()
    go.set()                    # held until here: the recording was not delayed by it
    r2 = desk.pm.resume("owner")
    restarted = desk.pm.running("owner") is not run
    r = f.result(30)
    print(f"\nSLOWREADER-KILL: 1.5s after kill: status={st[:30]!r} pending done={done}; resume returned {r2[:30]!r} "
          f"restarted={restarted}; request ended {r.outcome} {r.reason} after {time.time()-t0:.1f}s; thread={seen[0][1]}")
    go.set()
    desk.close()
    assert st.startswith("failed") and done


def test_slow_reader_hook_and_a_reply(tmp_path):
    desk = desk_(tmp_path, level="subprocess", mode="answer")
    ok = desk.request("w", deadline=desk.pm.wall() + timedelta(seconds=60)).result(30)
    entered, seen = slow_on(desk, "degraded", 5)
    desk.do("owner", wait=False, raw=frame(tmp_path, "d", {"_ctl": "degraded", "reason": "a"}))
    assert entered.wait(30)
    desk.pm._set_status("owner", "running")      # the record is running again: requests are queued
    t0 = time.time()
    r = desk.request("p", deadline=desk.pm.wall() + timedelta(seconds=60)).result(30)
    print(f"\nSLOWREADER-REPLY: warm {ok.outcome}; asked while the reader is in the hook: {r.outcome} {r.reason} "
          f"after {time.time()-t0:.1f}s")
    time.sleep(1)
    desk.close()


@pytest.mark.parametrize("secs", [5, 18])
def test_slow_hook_on_a_starts_running(tmp_path, secs):
    desk = desk_(tmp_path, level="subprocess", mode="silent")
    desk.pm.disable("owner", operator="op")
    entered, seen = slow_on(desk, "running", secs)
    t0 = time.time()
    got = desk.pm.enable("owner", operator="op")
    el = time.time() - t0
    time.sleep(1)
    run = desk.pm.running("owner")
    print(f"\nSLOWSTART {secs}s: enable returned {got[:60]!r} after {el:.1f}s; status now {desk.pm.status('owner')[:60]!r}; "
          f"child alive {run.proc.poll() is None}; heard {seen}")
    time.sleep(2)
    desk.close()


def test_raising_hook_on_a_childs_degraded(tmp_path):
    desk = desk_(tmp_path, level="subprocess", mode="answer")
    entered, seen = slow_on(desk, "degraded", 0, raise_=True)
    died = []
    threading.excepthook = lambda a: died.append(repr(a.exc_value))
    desk.do("owner", wait=False, raw=frame(tmp_path, "d", {"_ctl": "degraded", "reason": "a"}))
    assert entered.wait(30)
    time.sleep(1)
    print(f"\nRAISE-DEGRADED: status {desk.pm.status('owner')[:70]!r}; heard {[s for s,_ in seen]}; threads died {died}")
    desk.close()


import pytest
