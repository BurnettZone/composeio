"""Layer 1's in-host core: a status is RECORDED at the moment of its change, and TOLD to the host
after, by a queued and ordered tell that nothing waits for. The reproductions of a change not
recorded while a hook is slow, and of a sink that raises, are
test_reqrep_status_recorded_during_hook.py and test_reqrep_hook_faults_and_probes.py, with their
helper common.py. These are the two rules those files
do not cover:
- (3) a stop and a disable advance the run's generation: what the run reports after its 'stopped'
  is dropped and counted as superseded, so the host hears 'stopped' last, and a resume whose checks
  fail keeps its 'failed'; a start advances it too, also after a stop that raised before 'stopped';
- (4) a health probe's result carries its probe's number; a result older than the newest one taken
  is dropped, also when the newer one changed nothing.
And three pins: a KeyboardInterrupt in the sink leaves the next tell free; a run used without the
manager's teller tells its sink outside its lock (a sink may call the run); and the ending of a
recorded 'failed' ends the requests of its own run's peer, never a newer run's."""
from __future__ import annotations

import json
import threading

import pytest

from compose_plugins.runner import InprocessPlugin

from reqrep_helpers import LONG, VERB, Desk
from wave2_helpers import told, wait_for


def _desk(tmp_path, level="inprocess"):
    desk = Desk(tmp_path, level=level)
    desk.add("owner", {"answers": [VERB]}, mode="silent")
    desk.allowed.add(("harness:t", VERB))
    return desk


def _heard(desk):
    heard, real = [], desk.host.publish_status

    def hook(domain, status):
        heard.append(status)
        real(domain, status)
    desk.host.publish_status = hook
    return heard


def _drift(domain, ui):
    raise RuntimeError("drift")


def _late(desk, reporter, status):
    """A report through a run's own sink, then what the run does after its lock: nudge the tell
    (at c287035 the sink told by itself and its teller took the sink as an argument)."""
    reporter(status)
    teller = desk.pm._tellers.get("owner")
    if teller is not None and hasattr(teller, "_sink"):
        teller.tell()


@pytest.mark.parametrize("then", ["disable", "resume-that-fails"])
def test_a_report_after_the_runs_stopped_is_dropped(then, tmp_path):
    """(3) The run's own sink, used after the run was stopped by a disable or by a resume whose
    checks then fail: the report is not recorded, not told, and counted as superseded."""
    desk = _desk(tmp_path)
    heard = _heard(desk)
    reporter = desk.pm.running("owner").on_status
    if then == "disable":
        desk.pm.disable("owner", operator="op")
    else:
        desk.pm._status["owner"] = "failed(forced)"
        desk.pm._checked = _drift
        assert desk.pm.resume("owner").startswith("failed(RuntimeError: drift")
    before = desk.pm.statuses_superseded
    _late(desk, reporter, "degraded(late)")
    desk.settle()
    told(desk.pm)                                      # told by the teller's own thread
    recorded, counted = desk.pm._status.get("owner"), desk.pm.statuses_superseded - before
    print(f"\n{then}: host heard {heard}; recorded {recorded}; counted {counted}")
    desk.close()
    assert "degraded(late)" not in heard and counted == 1
    if then == "disable":
        assert heard[-1] == "stopped" and recorded is None
    else:
        assert recorded.startswith("failed(RuntimeError: drift")


def test_a_childs_line_read_after_disable_is_dropped(tmp_path):
    """(3) with a real child: its reader is held just before it takes a 'degraded' line, the
    operator disables meanwhile, then the reader goes on. The host hears 'stopped' last."""
    desk = _desk(tmp_path, level="subprocess")
    heard = _heard(desk)
    run = desk.pm.running("owner")
    entered, go, real = threading.Event(), threading.Event(), run._set

    def held(status):
        if threading.current_thread() is run._reader and status.startswith("degraded"):
            entered.set()
            go.wait(LONG)
        return real(status)
    run._set = held
    frame = tmp_path / "late"
    frame.write_bytes(json.dumps({"_ctl": "degraded", "reason": "late"}).encode() + b"\n")
    desk.do("owner", wait=False, raw=str(frame))
    assert entered.wait(LONG)
    desk.pm.disable("owner", operator="op")
    go.set()
    run._reader.join(LONG)
    desk.settle()
    told(desk.pm)
    print(f"\ndisable: host heard {heard}; recorded {desk.pm._status.get('owner')}; "
          f"superseded {desk.pm.statuses_superseded}")
    desk.close()
    assert heard[-1] == "stopped" and desk.pm.statuses_superseded == 1


class _Plain:
    def __init__(self, config=None):
        self.config = config

    def start(self, bus):
        pass

    def stop(self):
        pass

    def health_reason(self):
        return None


def _two_probes(older, newer):
    """Probe 1 is held inside health_reason while probe 2 runs whole; then probe 1 returns."""
    heard = []
    run = InprocessPlugin(_Plain, None, None, heard.append, poll_s=3600)
    run.start()
    entered, go = threading.Event(), threading.Event()

    def first():
        entered.set()
        assert go.wait(LONG)
        return older()
    run.instance.health_reason = first
    held = threading.Thread(target=run.tick, daemon=True)
    held.start()
    assert entered.wait(LONG)
    run.instance.health_reason = newer
    run.tick()
    go.set()
    held.join(LONG)
    run.stop()
    return heard


def _raises():
    raise RuntimeError("old answer")


@pytest.mark.parametrize("newer", ["same-as-last", "a-change"])
def test_an_older_probes_result_is_dropped(newer):
    """(4) The older probe finishes last with a 'failed'; it is dropped, also when the newer probe
    found nothing new (its 'running' is what the run already said)."""
    heard = _two_probes(_raises, (lambda: None) if newer == "same-as-last" else (lambda: "b"))
    print(f"\n{newer}: heard {heard}")
    want = ["running"] if newer == "same-as-last" else ["running", "degraded(b)"]
    assert heard == want + ["stopped"], heard


def test_control_probes_in_order_are_each_taken():
    """(4) control: probes one after another are each taken, the last one last."""
    heard = []
    run = InprocessPlugin(_Plain, None, None, heard.append, poll_s=3600)
    run.start()
    for reason in ("a", None, "b"):
        run.instance.health_reason = lambda r=reason: r
        run.tick()
    run.instance.health_reason = _raises
    run.tick()
    run.stop()
    print(f"\nheard {heard}")
    assert heard == ["running", "degraded(a)", "running", "degraded(b)",
                     "failed(health_reason raised RuntimeError: old answer)", "stopped"]


def test_a_sink_that_raises_keyboardinterrupt_leaves_the_next_tell_free():
    """(2) A BaseException that is not an Exception goes to the caller that was telling, and the
    teller is free for the next tell, which tells what waits."""
    from compose_plugins.runner import StatusTeller
    heard = []

    def sink(item):
        if item == "a":
            raise KeyboardInterrupt
        heard.append(item)
    teller = StatusTeller(sink, "printer")
    teller.put("a")
    teller.put("b")
    with pytest.raises(KeyboardInterrupt):
        teller.tell()
    teller.tell()
    print(f"\nheard {heard}")
    assert heard == ["b"]


@pytest.mark.parametrize("kind", ["inprocess", "subprocess"])
def test_a_run_without_the_managers_teller_tells_its_sink_outside_its_lock(kind):
    """A run used on its own (no tell_through) tells its sink after letting its lock go, so a sink
    may call back into the run; after tell_through, the sink is the manager's record."""
    from compose_plugins import runner as R
    heard = []
    if kind == "inprocess":
        run = InprocessPlugin(_Plain, None, None, lambda s: (heard.append(s), run.tick()),
                              poll_s=3600)
        go = run.start
    else:
        run = R.SubprocessPlugin(domain="printer", entry="x:y", sys_path=[], config={}, bus=None,
                                 publishes=set(), subscribes=set(),
                                 on_status=lambda s: (heard.append(s),
                                                     s == "running" and run._set("degraded(b)")))
        go = lambda: run._set("running")                       # noqa: E731
    t = threading.Thread(target=go, daemon=True)
    t.start()
    t.join(5)
    print(f"\n{kind}: hung {t.is_alive()}; heard {heard}")
    assert not t.is_alive(), "the sink was called under the run's lock"
    assert heard == ["running"] if kind == "inprocess" else heard == ["running", "degraded(b)"]


def test_an_ending_submitted_late_ends_no_request_of_a_newer_run(tmp_path):
    """(2) The ending of a recorded 'failed' ends the requests of the run it was recorded for: its
    hand-off to the dispatch thread is held back until the operator has resumed and the new run
    holds a pending request, which it does not end."""
    from datetime import timedelta
    import time
    desk = _desk(tmp_path)
    old = desk.pm.running("owner")
    old._stop.set()                                    # only the tick below probes
    time.sleep(old.poll_s + 0.3)
    desk.settle()                                      # the dispatch thread is there
    real, entered, go = desk.pm._submit, threading.Event(), threading.Event()

    def held(job):
        if threading.current_thread().name == "late" and not entered.is_set():
            entered.set()
            assert go.wait(LONG)
        return real(job)
    desk.pm._submit = held
    old.instance.health_reason = _raises
    late = threading.Thread(target=old.tick, daemon=True, name="late")
    late.start()
    assert entered.wait(LONG)
    assert desk.pm.resume("owner") == "running"
    fut = desk.request("p", deadline=desk.pm.wall() + timedelta(seconds=300))
    assert wait_for(lambda: desk.lines("owner", "handle"), LONG)
    go.set()
    late.join(LONG)
    desk.settle()
    ended = fut.done() and (fut.result().outcome, fut.result().reason)
    print(f"\nnew run's request ended by the old run's late ending: {ended}")
    desk.close()
    assert ended is False


def test_a_start_after_a_stop_that_raised_begins_a_new_generation(tmp_path):
    """(3) A start's own step to a new generation: the old run's stop raises before it records
    'stopped' (the resume that cleared it is a failed one), the operator resumes again, and a
    report through the old run's sink is dropped and counted, not recorded over the new run."""
    from compose_plugins.runner import InprocessPlugin as Run
    desk = _desk(tmp_path)
    heard = _heard(desk)
    old = desk.pm.running("owner")
    reporter = old.on_status

    def broken_stop():
        raise RuntimeError("stop raised")
    old.stop = broken_stop
    desk.pm._status["owner"] = "failed(forced)"
    first = desk.pm.resume("owner")
    second = desk.pm.resume("owner")
    before = desk.pm.statuses_superseded
    _late(desk, reporter, "degraded(late)")
    desk.settle()
    told(desk.pm)
    status, counted = desk.pm.status("owner"), desk.pm.statuses_superseded - before
    print(f"\nresumes {first[:30]}, {second}; status {status}; counted {counted}; heard {heard}")
    Run.stop(old)
    desk.close()
    assert first.startswith("failed(RuntimeError: stop raised") and second == "running"
    assert status == "running" and counted == 1 and "degraded(late)" not in heard
