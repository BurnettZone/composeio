"""Hook faults, slow hooks, probes, locks."""
import json, os, signal, threading, time
from datetime import timedelta
from common import *


def test_raising_hook_strands_a_childs_failed(tmp_path):
    """The host's hook raises once, on a status, while the child's crash is being reported."""
    desk = desk_(tmp_path, level="subprocess", mode="silent")
    f = desk.request("p", deadline=desk.pm.wall() + timedelta(seconds=15))
    assert wait_for(lambda: desk.lines("owner", "handle"), 30)
    entered, go = threading.Event(), threading.Event()
    heard = []
    real = desk.host.publish_status
    def hook(domain, status):
        heard.append(status[:30])
        if status.startswith("degraded"):
            entered.set(); go.wait(30)
            raise RuntimeError("hook raised")
    desk.host.publish_status = hook
    p = tmp_path / "deg"; p.write_bytes(b'{"_ctl":"degraded","reason":"a"}\n')
    run = desk.pm.running("owner")
    # a status told by another thread than the reader
    other = threading.Thread(target=lambda: _quiet_call(desk.pm._set_status, "owner", "degraded(x)"), daemon=True)
    other.start()
    assert entered.wait(30)
    os.kill(run.pid, signal.SIGKILL)
    run._reader.join(20)
    go.set(); other.join(20)
    t0 = time.time()
    r = f.result(40)
    print(f"\nraising hook: heard {heard}; status {desk.pm.status('owner')[:30]}; pending {r.outcome} {r.reason} after {time.time()-t0:.1f}s")
    desk.close()
    assert any(s.startswith("failed") for s in heard) and r.reason == "owner-stopped"


def _quiet_call(fn, *a):
    try: fn(*a)
    except RuntimeError: pass


def test_slow_hook_delays_the_end_of_a_crashed_childs_request(tmp_path):
    """A child is killed while the host's hook holds its degraded status: its request still ends
    failed(owner-stopped) while the hook is held. The request's deadline is far (300 s), and the
    hook holds longer than the test waits, so the ending can come neither from the deadline nor
    from the hook letting go."""
    desk = desk_(tmp_path, level="subprocess", mode="silent")
    f = desk.request("p", deadline=desk.pm.wall() + timedelta(seconds=300))
    assert wait_for(lambda: desk.lines("owner", "handle"), LIVENESS_S)
    entered, go, left = threading.Event(), threading.Event(), threading.Event()
    def hook(domain, status):
        if status.startswith("degraded"):
            entered.set(); go.wait(4 * LIVENESS_S)          # held past every wait of the test
            left.set()
    desk.host.publish_status = hook
    p = tmp_path / "deg"; p.write_bytes(b'{"_ctl":"degraded","reason":"a"}\n')
    run = desk.pm.running("owner")
    other = threading.Thread(target=desk.pm._set_status, args=("owner", "degraded(x)"), daemon=True)
    other.start()
    try:
        assert entered.wait(LIVENESS_S)
        os.kill(run.pid, signal.SIGKILL)
        failed = wait_for(lambda: desk.pm.status("owner").startswith("failed"), LIVENESS_S)
        done = wait_for(f.done, LIVENESS_S)
        end = (f.result(0).outcome, f.result(0).reason) if done else None
        held = not left.is_set()                              # the hook still holds degraded
    finally:
        go.set(); other.join(LIVENESS_S)
        desk.close()
    print(f"\nslow hook: failed {failed}; ended while the hook held {done and held}: {end}")
    assert failed and held, (failed, held)
    assert end == ("failed", "owner-stopped"), end


def test_delayed_failed_ends_a_request_of_the_recovered_run(tmp_path):
    """Same run: failed then running again, while the host's hook holds an older status."""
    desk = desk_(tmp_path, mode="silent")
    entered, go = threading.Event(), threading.Event()
    def hook(domain, status):
        if status == "degraded(a)":
            entered.set(); go.wait(30)
    desk.host.publish_status = hook
    run = desk.pm.running("owner")
    say = ["a"]
    def hr():
        if say[0] == "boom": raise RuntimeError("boom")
        return say[0]
    run.instance.health_reason = hr
    t = threading.Thread(target=run.tick, daemon=True); t.start()
    assert entered.wait(30)
    def step(v):
        say[0] = v
        x = threading.Thread(target=run.tick, daemon=True); x.start(); x.join(LIVENESS_S)
    step("boom"); step(None)
    status = desk.pm.status("owner")
    f = desk.request("p", deadline=desk.pm.wall() + timedelta(seconds=300))
    desk.settle()
    before = f.done()
    go.set(); t.join(20); time.sleep(.5); desk.settle()
    after = f.done() and (f.result().outcome, f.result().reason)
    print(f"\nstale failed: status at ask {status}; ended before release {before}; after release {after}")
    desk.close()
    assert after is False


def test_older_probe_taken_after_a_newer_one(tmp_path):
    desk = desk_(tmp_path, mode="silent")
    run = desk.pm.running("owner")
    entered, go = threading.Event(), threading.Event()
    first = [True]
    def hr():
        if first[0]:
            first[0] = False; entered.set(); go.wait(10)
            raise RuntimeError("old answer")
        return "newer"
    run.instance.health_reason = hr
    quiet_probes(run)
    first[0] = True; entered.clear()
    t = threading.Thread(target=run.tick, daemon=True); t.start()
    assert entered.wait(LIVENESS_S)
    x = threading.Thread(target=run.tick, daemon=True); x.start(); x.join(LIVENESS_S)
    go.set(); t.join(20); x.join(20)
    print(f"\ntwo probes: newer finished first; status {desk.pm.status('owner')[:60]}")
    st = desk.pm.status("owner")
    desk.close()
    assert st == "degraded(newer)"


def test_locks_held_at_health_reason(tmp_path):
    desk = desk_(tmp_path, mode="silent")
    seen = []
    def free(lock):
        box = []
        def t():
            ok = lock.acquire(timeout=1)
            if ok: lock.release()
            box.append(ok)
        th = threading.Thread(target=t); th.start(); th.join()
        return box[0]
    def probe_locks(where):
        run = desk.pm._running.get("owner")
        locks = {"gen_guard": desk.pm._gen_guard, "domain_op": desk.pm._lock("owner"),
                 "locks_guard": desk.pm._locks_guard, "pending": desk.pm._pending_lock,
                 "submit": desk.pm._submit_lock}
        if run is not None:
            locks["run"] = run._lock; locks["run_teller"] = run._teller._lock
        if "owner" in desk.pm._tellers: locks["dom_teller"] = desk.pm._tellers["owner"]._lock
        seen.append((where, [k for k, v in locks.items() if not free(v)]))
    from compose_plugins import runner as R
    where = ["enable"]
    real_tick = R.InprocessPlugin.tick
    def tick(self):
        if self.instance is not None:
            self.instance.health_reason = lambda: probe_locks(where[0])
        return real_tick(self)
    R.InprocessPlugin.tick = tick
    try:
        desk.pm.disable("owner", operator="op"); desk.pm.enable("owner", operator="op")
        where[0] = "pm.tick"; desk.pm.tick()
        where[0] = "poll"; time.sleep(1.2)
    finally:
        R.InprocessPlugin.tick = real_tick
    uniq = sorted({(w, tuple(h)) for w, h in seen})
    print(f"\nlocks held while health_reason runs: {uniq} ({len(seen)} probes)")
    desk.close()
    assert seen
