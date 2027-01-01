"""Layer 1's in-host core: how a plug-in's statuses reach the host. Three rules shape it:
- (1) every status report carries its run's generation; the manager records a status, and submits
  _owner_gone, only for the current generation; a superseded run's report is dropped and counted;
- (2) one ordered status hand-off per plug-in: never told from inside a lock, never told again by a
  racing path, so a run's last status is heard last; the host's publish_status is never called for
  one domain while an earlier call for it is still running;
- (3) health_reason() is asked outside the plug-in's lock.
The last two tests (a change handed off under the lock it was taken in) were added because a
fault planted in that gap was not caught by the others: they hold the gap after the lock open.
More reproductions are in test_reqrep_status_never_stale.py.
Recording a status at once and telling it later changed three of these: a run's sink now only
RECORDS (the control below nudges the domain's tell, as a run does after its lock), a sink that
raises strands nothing (what waits is told first, then the error is raised), and the in-process
tick takes its lock twice (the probe's number first), so its gap test holds the second release."""
from __future__ import annotations

import threading
from datetime import timedelta

import pytest

from compose_plugins import runner as R
from compose_plugins.runner import InprocessPlugin

from reqrep_helpers import LIVENESS_S, LONG, VERB, Desk
from wave2_helpers import wait_for


def _desk(tmp_path, mode="silent"):
    desk = Desk(tmp_path, level="inprocess")
    desk.add("owner", {"answers": [VERB]}, mode=mode)
    desk.allowed.add(("harness:t", VERB))
    return desk


def _fail_and_resume(desk):
    """The run turns failed (its own tick tells it, nothing held), then the operator resumes it."""
    old = desk.pm.running("owner")

    def sick():
        raise RuntimeError("unwell")
    old.instance.health_reason = sick
    old.tick()
    assert desk.pm.status("owner").startswith("failed")
    assert desk.pm.resume("owner") == "running"
    assert desk.pm.running("owner") is not old


@pytest.mark.parametrize("which", ["superseded", "control-current"])
def test_a_superseded_runs_report_is_dropped_and_counted(which, tmp_path):
    """A report made through a run's own status sink after that run was replaced (a resume) is
    dropped: the status is not recorded, the host is not told it, the new run's pending request
    is not ended (no _owner_gone), and the drop is counted. Control: the same report through the
    sink of the run that is current is recorded, told, ends the pending request, and is not
    counted."""
    desk = _desk(tmp_path)
    reporter = desk.pm.running("owner").on_status      # the sink bound to this run
    if which == "superseded":
        _fail_and_resume(desk)
    fut = desk.request("p", deadline=desk.pm.wall() + timedelta(seconds=300))
    assert wait_for(lambda: desk.lines("owner", "handle"), LONG)
    before = getattr(desk.pm, "statuses_superseded", 0)
    told = len(desk.host.statuses)
    reporter("failed(a late report)")
    desk.pm._tellers["owner"].tell()                   # what the run does after its lock
    desk.settle()
    teller = desk.pm._tellers["owner"]                 # told by the teller's own thread
    assert wait_for(lambda: not teller._waiting and not teller._telling, LONG)
    status = desk.pm.status("owner")
    ended = fut.done() and (fut.result().outcome, fut.result().reason)
    heard = [s for _d, s in desk.host.statuses[told:]]
    counted = getattr(desk.pm, "statuses_superseded", 0) - before
    desk.close()
    print(f"\n{which}: status {status}; request ended {ended}; host heard {heard}; "
          f"counted {counted}")
    if which == "superseded":
        assert status == "running" and ended is False and heard == [] and counted == 1
    else:
        assert status == "failed(a late report)" and ended == ("failed", "owner-stopped")
        assert heard == ["failed(a late report)"] and counted == 0


def test_the_host_hook_is_never_called_twice_at_once_for_one_domain(tmp_path):
    """The old run's 'failed' is slow in the host's publish_status; the operator resumes meanwhile.
    The hook's calls for the domain do not overlap, and the last call to leave it is the new
    run's 'running' (the hook's own view ends right, not only the manager's)."""
    desk = _desk(tmp_path, mode="answer")
    entered, go = threading.Event(), threading.Event()
    real = desk.host.publish_status
    calls, inside = [], []

    def publish(domain, status):
        inside.append(status)
        calls.append(("enter", status[:16], len(inside)))
        if status.startswith("failed") and not entered.is_set():
            entered.set()
            go.wait(LONG)
        real(domain, status)
        inside.remove(status)
        calls.append(("leave", status[:16], len(inside)))
    desk.host.publish_status = publish
    old = desk.pm.running("owner")

    def sick():
        raise RuntimeError("unwell")
    old.instance.health_reason = sick
    tick = threading.Thread(target=old.tick, daemon=True)
    tick.start()
    assert entered.wait(LONG)
    resume = threading.Thread(target=desk.pm.resume, args=("owner",), daemon=True)
    resume.start()
    resume.join(3)           # a window to look through, not a margin: resume waits behind the held hook up to its own bound
    go.set()
    tick.join(LONG)
    resume.join(LONG)
    status, seen = desk.pm.status("owner"), list(calls)         # before close() tells 'stopped'
    desk.close()
    print(f"\ncalls {seen}; status {status}")
    assert max(n for _w, _s, n in seen) == 1, seen
    assert [s for w, s, _n in seen if w == "leave"][-1] == "running", seen
    assert status == "running"


class _Plain:
    def __init__(self, config=None):
        self.config = config

    def start(self, bus):
        pass

    def stop(self):
        pass

    def health_reason(self):
        return None


def test_health_reason_is_asked_outside_the_plugins_lock():
    """(3) The probe runs with the plug-in's lock free: one that reads the lock sees it free, and
    one that stops its own run from inside health_reason returns (with the lock held around the
    probe it would wait for itself) and the host hears 'stopped' last."""
    heard, seen = [], []
    run = InprocessPlugin(_Plain, None, None, heard.append, poll_s=3600)
    run.start()
    run.instance.health_reason = lambda: seen.append(run._lock.locked())
    run.tick()

    def stop_from_the_probe():
        run.stop()
    run.instance.health_reason = stop_from_the_probe
    tick = threading.Thread(target=run.tick, daemon=True)
    tick.start()
    tick.join(LIVENESS_S)
    hung = tick.is_alive()
    print(f"\nlock held at the probe {seen}; tick hung {hung}; heard {heard}")
    assert seen == [False]
    assert not hung, "a probe that stops its own run waits for the lock around it"
    assert heard[-1] == "stopped", heard


def test_subprocess_run_three_changes_heard_in_order_last_is_last():
    """(2) for the run in its own process: two tickers and a stop, on SubprocessPlugin._set.
    A first change is held in the host's sink; a second change and a third are taken meanwhile on
    other threads. The host hears each once, in the order taken, the third last."""
    gates = {s: (threading.Event(), threading.Event()) for s in ("degraded(a)", "degraded(b)")}
    heard = []

    def sink(status):
        g = gates.get(status)
        if g and not g[0].is_set():
            g[0].set()
            assert g[1].wait(LONG)
        heard.append(status)
    run = R.SubprocessPlugin(domain="printer", entry="x:y", sys_path=[], config={}, bus=None,
                             publishes=set(), subscribes=set(), on_status=sink)
    t1 = threading.Thread(target=run._set, args=("degraded(a)",), daemon=True)
    t1.start()
    assert gates["degraded(a)"][0].wait(LONG)
    gates["degraded(b)"][0].set()                  # the second change's own tell may pass
    t2 = threading.Thread(target=run._set, args=("degraded(b)",), daemon=True)
    t2.start()
    t2.join(LIVENESS_S)
    gates["degraded(b)"][0].clear()                # hold any later tell of b
    gates["degraded(a)"][1].set()
    wait_for(lambda: gates["degraded(b)"][0].is_set() or not t1.is_alive(), LIVENESS_S)
    t3 = threading.Thread(target=run._set, args=("running",), daemon=True)
    t3.start()
    t3.join(LIVENESS_S)
    gates["degraded(b)"][1].set()
    t1.join(LONG)
    t3.join(LONG)
    print(f"\nheard {heard}")
    assert heard == ["degraded(a)", "degraded(b)", "running"], heard


def test_a_sink_that_raises_never_strands_what_waits(caplog):
    """A sink that raises is caught by the teller: what waits is told at once,
    in order, by the same tell; the error is counted each time and logged once for its kind, and
    once all is told the first error goes to the caller that was telling."""
    heard = []

    def sink(item):
        if item in ("a", "c"):
            if item == "a":
                teller.put("b")            # queued while "a" is being told
            raise RuntimeError("the host's hook raised")
        heard.append(item)
    teller = R.StatusTeller(sink, "printer")
    teller.put("a")
    with pytest.raises(RuntimeError):
        teller.tell()
    assert heard == ["b"]
    teller.put("c")
    teller.put("d")
    with pytest.raises(RuntimeError):
        teller.tell()
    logged = [r for r in caplog.records if "status of printer" in r.getMessage()]
    print(f"\nheard {heard}; raised {teller.raised}; logged {len(logged)}")
    assert heard == ["b", "d"] and teller.raised == 2 and len(logged) == 1


class _GatedLock:
    """A lock that, the ``nth`` time ``thread_name`` lets it go, lets it go and then waits for
    ``go`` before returning: the gap between a change taken under the lock and what follows it."""

    def __init__(self, thread_name, nth=1):
        self._real, self.thread_name, self.left = threading.Lock(), thread_name, nth
        self.entered, self.go = threading.Event(), threading.Event()

    def __enter__(self):
        self._real.acquire()
        return self

    def __exit__(self, *exc):
        self._real.release()
        if threading.current_thread().name == self.thread_name and not self.entered.is_set():
            self.left -= 1
            if self.left:
                return False
            self.entered.set()
            assert self.go.wait(LONG)
        return False

    def locked(self):
        return self._real.locked()


def _second_change_in_the_gap(lock, first, second):
    """``first()`` runs on the thread the lock holds back right after its change; ``second()``
    runs in that gap on this thread."""
    held = threading.Thread(target=first, daemon=True, name=lock.thread_name)
    held.start()
    assert lock.entered.wait(LONG)
    second()
    lock.go.set()
    held.join(LONG)


def test_a_change_is_handed_off_under_the_lock_it_was_taken_in():
    """(2) for the in-process run: a change is put in the hand-off before the lock is let go, so a
    second change taken in the gap after the lock cannot be heard before it, and the host hears
    the run's last status last."""
    heard = []
    run = InprocessPlugin(_Plain, None, None, heard.append, poll_s=3600)
    run.start()
    run._lock = lock = _GatedLock("first-tick", nth=2)     # 1: the probe's number; 2: the change
    run.instance.health_reason = lambda: "a"

    def second():
        run.instance.health_reason = lambda: "b"
        run.tick()
    _second_change_in_the_gap(lock, run.tick, second)
    print(f"\nheard {heard}; last taken {run._last}")
    assert heard == ["running", "degraded(a)", "degraded(b)"], heard


def test_the_subprocess_runs_change_is_handed_off_under_its_lock():
    """(2) the same for the run in its own process: SubprocessPlugin._set puts the status in its
    hand-off under _status_lock."""
    heard = []
    run = R.SubprocessPlugin(domain="printer", entry="x:y", sys_path=[], config={}, bus=None,
                             publishes=set(), subscribes=set(), on_status=heard.append)
    run._status_lock = lock = _GatedLock("first-set")
    _second_change_in_the_gap(lock, lambda: run._set("degraded(a)"),
                              lambda: run._set("running"))
    print(f"\nheard {heard}; last taken {run.status}")
    assert heard == ["degraded(a)", "running"], heard
