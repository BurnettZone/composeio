"""Is a change RECORDED while the host's hook holds an earlier status of the same run?
Public surface only (tick, status, request, resume). Also a stale probe with a pending request."""
import threading
from datetime import timedelta
import pytest
from common import *
from reqrep_helpers import quick_start_bound


def _held(tmp_path, hold):
    desk = desk_(tmp_path, mode="answer")
    entered, go = threading.Event(), threading.Event()
    def hook(domain, status):
        if status == hold and not entered.is_set():
            entered.set(); go.wait(30)
    desk.host.publish_status = hook
    run = desk.pm.running("owner")
    say = [hold]
    def hr():
        if say[0].startswith("failed"): raise RuntimeError("boom")
        return None if say[0] == "running" else say[0][9:-1]
    run.instance.health_reason = hr
    def change(v):
        say[0] = v
        x = threading.Thread(target=desk.pm.tick, daemon=True); x.start(); x.join(LIVENESS_S)
        assert not x.is_alive()
    t = threading.Thread(target=run.tick, daemon=True); t.start()
    assert entered.wait(30)
    return desk, run, change, go


def test_a_failure_while_the_hook_holds_degraded(tmp_path, monkeypatch):
    quick_start_bound(monkeypatch, 2.0)          # the resume below waits out its start's bound
    desk, run, change, go = _held(tmp_path, "degraded(a)")
    change("failed")
    status = desk.pm.status("owner")
    desk.pm.resume("owner")
    restarted = desk.pm.running("owner") is not run
    print(f"\nrun is failed (run._last={run._last[:30]}); manager status {status}; resume restarted it: {restarted}")
    go.set(); desk.close()
    assert status.startswith("failed") and restarted


def test_a_recovery_while_the_hook_holds_failed(tmp_path):
    desk, run, change, go = _held(tmp_path, "failed(health_reason raised RuntimeError: boom)")
    change("running")
    status = desk.pm.status("owner")
    r = desk.request("r", deadline=desk.pm.wall() + timedelta(seconds=4)).result(LIVENESS_S)
    print(f"\nrun is running again (run._last={run._last}); manager status {status[:30]}; request {r.outcome} {r.reason}")
    go.set(); desk.close()
    assert status == "running" and r.outcome == "answer"


def test_stale_probe_ends_a_healthy_pending_request(tmp_path):
    desk = desk_(tmp_path, mode="silent")
    run = desk.pm.running("owner")
    quiet_probes(run)                                     # only the two ticks below probe
    f = desk.request("p", deadline=desk.pm.wall() + timedelta(seconds=300))
    desk.settle()
    entered, go, first = threading.Event(), threading.Event(), [True]
    def hr():
        if first[0]:
            first[0] = False; entered.set(); go.wait(10)
            raise RuntimeError("old answer")
        return None
    run.instance.health_reason = hr
    t = threading.Thread(target=desk.pm.tick, daemon=True); t.start()
    assert entered.wait(LIVENESS_S)
    x = threading.Thread(target=desk.pm.tick, daemon=True); x.start(); x.join(LIVENESS_S)
    go.set(); t.join(20); x.join(20); desk.settle()
    got = f.done() and (f.result().outcome, f.result().reason)
    print(f"\nolder probe finished last: status {desk.pm.status('owner')[:60]}; pending request {got}")
    desk.close()
    assert got is False
