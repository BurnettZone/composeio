"""Can the host hear a stale status last? Real PluginManager, in-process plug-in."""
import threading, time
from datetime import timedelta
from compose_plugins.runner import InprocessPlugin
from reqrep_helpers import LIVENESS_S, LONG, VERB, Desk, quick_start_bound
from wave2_helpers import wait_for


def _desk(tmp_path, mode="answer"):
    desk = Desk(tmp_path, level="inprocess")
    desk.add("owner", {"answers": [VERB]}, mode=mode)
    desk.allowed.add(("harness:t", VERB))
    return desk


def _sick(run):
    def sick():
        raise RuntimeError("unwell")
    run.instance.health_reason = sick


def _ask(desk, rid):
    f = desk.request(rid, deadline=desk.pm.wall() + timedelta(seconds=4))
    r = f.result(LIVENESS_S)
    return (r.outcome, r.reason)


def test_control_resume_after_failed_tick_has_finished(tmp_path):
    desk = _desk(tmp_path)
    old = desk.pm.running("owner")
    _sick(old)
    old.tick()
    assert desk.pm.status("owner").startswith("failed")
    desk.pm.resume("owner")
    got = desk.pm.status("owner"), _ask(desk, "a")
    print("\ncontrol", got)
    desk.close()
    assert got == ("running", ("answer", None))


def test_old_runs_late_tell_after_resume(tmp_path):
    """The tick of the old run is slow inside the host's status sink (publish_status); the
    operator resumes meanwhile. The old run's tail must not overwrite the new run's status."""
    desk = _desk(tmp_path)
    entered, go = threading.Event(), threading.Event()
    real = desk.host.publish_status
    heard = []

    def publish(domain, status):
        heard.append(status[:24])
        if status.startswith("failed") and not entered.is_set():
            entered.set()
            go.wait(LONG)
        real(domain, status)
    desk.host.publish_status = publish
    old = desk.pm.running("owner")
    _sick(old)
    tick = threading.Thread(target=old.tick, daemon=True)
    tick.start()
    assert entered.wait(LONG)
    res = threading.Thread(target=desk.pm.resume, args=("owner",), daemon=True)
    res.start()
    res.join(3)      # a window to look through, not a margin: resume waits behind the held hook up to its own bound
    resumed_while_held = not res.is_alive()
    go.set()
    tick.join(LONG)
    res.join(LONG)
    new = desk.pm.running("owner")
    status = desk.pm.status("owner")
    got = _ask(desk, "b")
    print(f"\nresumed while held {resumed_while_held}; new run alive "
          f"{new.instance is not None}; heard {heard}; status {status}; request {got}")
    desk.close()
    assert status == "running" and got == ("answer", None)


def test_status_sink_that_resumes_a_failed_plugin(tmp_path):
    """The same with one thread: a host that restarts a failed plug-in from publish_status."""
    desk = _desk(tmp_path)
    real = desk.host.publish_status
    heard, done = [], []

    def publish(domain, status):
        heard.append(status[:24])
        real(domain, status)
        if status.startswith("failed") and not done:
            done.append(1)
            desk.pm.resume(domain)
    desk.host.publish_status = publish
    old = desk.pm.running("owner")
    _sick(old)
    tick = threading.Thread(target=old.tick, daemon=True)
    tick.start()
    tick.join(10)
    hung = tick.is_alive()
    print(f"\ntick hung {hung}; heard {heard}")
    assert not hung, "deadlock"
    wait_for(lambda: desk.pm.status("owner") == "running", LONG)   # the hook runs on its own thread
    status = desk.pm.status("owner")
    got = _ask(desk, "c")
    print(f"status {status}; request {got}")
    desk.close()
    assert status == "running" and got == ("answer", None)


def test_three_changes_retell_overtaken(tmp_path):
    """One level up: the single retell is itself overtaken (two tickers and a stop)."""
    class P:
        def __init__(self, config=None): pass
        def start(self, bus): pass
        def stop(self): pass
        def health_reason(self): return None
    heard = []
    gates = {"degraded(a)": (threading.Event(), threading.Event()),
             "degraded(b)": (threading.Event(), threading.Event())}

    def sink(status):
        g = gates.get(status)
        if g and not g[0].is_set():
            g[0].set()
            assert g[1].wait(LONG)
        heard.append(status)
    run = InprocessPlugin(P, None, None, sink, poll_s=3600)
    run.start()
    run.instance.health_reason = lambda: "a"
    t1 = threading.Thread(target=run.tick, daemon=True); t1.start()
    assert gates["degraded(a)"][0].wait(LONG)
    # second ticker takes b; its own tell is b, held below
    run.instance.health_reason = lambda: "b"
    gates["degraded(b)"][0].set()      # let the second ticker's own tell pass
    t2 = threading.Thread(target=run.tick, daemon=True); t2.start(); t2.join(LIVENESS_S)
    gates["degraded(b)"][0].clear()    # now hold t1's retell of b
    gates["degraded(a)"][1].set()
    assert gates["degraded(b)"][0].wait(LONG)
    st = threading.Thread(target=run.stop, daemon=True); st.start(); st.join(LIVENESS_S)
    gates["degraded(b)"][1].set()
    t1.join(LONG); st.join(LONG)
    print(f"\nheard {heard}")
    assert heard[-1] == "stopped", heard


def test_late_tell_ends_the_new_runs_pending_request(tmp_path, monkeypatch):
    quick_start_bound(monkeypatch, 2.0)          # the resume below waits out its start's bound
    desk = _desk(tmp_path, mode="silent")
    entered, go = threading.Event(), threading.Event()
    real = desk.host.publish_status

    def publish(domain, status):
        if status.startswith("failed") and not entered.is_set():
            entered.set()
            go.wait(LONG)
        real(domain, status)
    desk.host.publish_status = publish
    old = desk.pm.running("owner")
    _sick(old)
    tick = threading.Thread(target=old.tick, daemon=True)
    tick.start()
    assert entered.wait(LONG)
    desk.pm.resume("owner")
    fut = desk.request("p", deadline=desk.pm.wall() + timedelta(seconds=300))
    assert wait_for(lambda: desk.lines("owner", "handle"), LONG)
    early = fut.done()
    go.set()
    tick.join(LONG)
    desk.settle()
    got = fut.done() and (fut.result().outcome, fut.result().reason)
    desk.pm.tick()
    status = desk.pm.status("owner")
    desk.close()
    print(f"\ndone before old tick went on: {early}; after: {got}; status {status}")
    assert not got, got
