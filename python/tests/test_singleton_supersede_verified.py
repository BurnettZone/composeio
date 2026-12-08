"""`acquire_singleton_superseding` never signals a pid it has not verified.

WHY.  Superseding reads the pid a lock file records and sends it SIGTERM, then SIGKILL.  A pid is only a number:
the process that wrote it may have died and the number been given to an unrelated program (a recycled pid), or
the file may be old, or another tool may have written it.  Signalling by number alone killed a whole pytest run
(see test_suite_lock_isolation.py for the shared-dir half of the same defect).  The rule these tests hold:

  * the lock file records, besides the pid, the holder's START TIME and COMMAND LINE (`pid`, `start=`, `cmd=`);
  * before SIGTERM, and again before SIGKILL, the recorded pid must still be that same process (same start
    time, same command line); if it is not, NO signal is sent, the lock is taken as stale, and one line is
    logged;
  * a record that carries no identity (an older writer) cannot be verified, so it is not signalled either, and
    the supersede yields (returns None) instead of taking a lock that may be live.

Real processes are used where a real process proves the point (a `sleep` this test starts and stops by its
pid); `os.kill` is replaced by a recorder where the point is WHICH signals would have been sent.  No Python
process is ever signalled here.
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time

import pytest

PUBLISHER = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir,
                                          "compose_projects", "intelligence", "publisher"))
if PUBLISHER not in sys.path:
    sys.path.insert(0, PUBLISHER)
import singleton as sg  # noqa: E402


def _ps(pid: int, field: str) -> str:
    out = subprocess.run(["ps", "-ww", "-o", f"{field}=", "-p", str(pid)], capture_output=True, text=True,
                         timeout=10, env=dict(os.environ, LC_ALL="C"))
    return out.stdout.strip()


@pytest.fixture
def sleeper():
    """A `sleep` this test starts; stopped at the end by its own pid after its command line is read."""
    proc = subprocess.Popen(["sleep", "300"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    yield proc
    if proc.poll() is None:
        cmd = _ps(proc.pid, "command")
        assert cmd.startswith("sleep"), f"pid {proc.pid} is not our sleep any more: {cmd!r}"
        os.kill(proc.pid, signal.SIGTERM)
    proc.wait(timeout=10)


def _hold(path: str, record: str):
    """Hold the flock on `path` from a separate open file (a live 'other instance') and write `record` in it."""
    fh = open(path, "a+")
    assert sg._flock_exclusive_nb(fh)
    fh.seek(0)
    fh.truncate()
    fh.write(record)
    fh.flush()
    return fh


class _Kills:
    """Replaces os.kill: records signals, sends none."""

    def __init__(self):
        self.calls: list[tuple[int, int]] = []

    def __call__(self, pid, sig):
        if sig != 0:
            self.calls.append((pid, int(sig)))


def _identity_record(pid: int, start: str | None = None, cmd: str | None = None) -> str:
    return (f"{pid}\nstart={start if start is not None else _ps(pid, 'lstart')}\n"
            f"cmd={cmd if cmd is not None else _ps(pid, 'command')}\n")


def test_the_lock_file_records_pid_start_time_and_command_line(tmp_path):
    fh = sg.acquire_singleton("idrole", lock_dir=str(tmp_path))
    try:
        assert fh is not None
        path = sg.singleton_lock_path("idrole", str(tmp_path))
        lines = open(path).read().splitlines()
        assert lines[0] == str(os.getpid())
        assert lines[1] == "start=" + _ps(os.getpid(), "lstart")
        assert lines[2] == "cmd=" + _ps(os.getpid(), "command")
        assert sg._recorded_pid(path) == os.getpid()        # a reader of the pid line still works
        assert sg.probe_singleton_path(path) == (True, os.getpid())
    finally:
        fh.close()


def test_a_recycled_pid_naming_another_program_is_not_signalled_and_the_lock_is_taken(tmp_path, sleeper, caplog):
    path = sg.singleton_lock_path("intelligence-launcher-x", str(tmp_path))
    # a lock whose recorded pid is now a `sleep`, while the record says it was a launcher started long ago
    held = _hold(path, _identity_record(sleeper.pid, "Mon Jan  1 00:00:00 2001", "/usr/bin/python3 launcher.py"))
    try:
        with caplog.at_level(logging.WARNING, logger="singleton"):
            fh = sg.acquire_singleton_superseding("intelligence-launcher-x", lock_dir=str(tmp_path),
                                                  grace_s=0.3, poll_s=0.02)
        assert fh is not None, "the stale lock should have been taken"
        assert sleeper.poll() is None, "the unrelated program was signalled"
        assert _ps(sleeper.pid, "command").startswith("sleep")
        assert open(path).read().splitlines()[0] == str(os.getpid())
        assert len([r for r in caplog.records if "stale" in r.getMessage()]) == 1
        fh.close()
    finally:
        held.close()


def test_same_command_line_but_other_start_time_is_not_the_recorded_process(tmp_path, sleeper):
    path = sg.singleton_lock_path("role-start", str(tmp_path))
    held = _hold(path, _identity_record(sleeper.pid, "Mon Jan  1 00:00:00 2001", None))
    try:
        fh = sg.acquire_singleton_superseding("role-start", lock_dir=str(tmp_path), grace_s=0.3, poll_s=0.02)
        assert fh is not None
        assert sleeper.poll() is None
        fh.close()
    finally:
        held.close()


def test_a_record_without_identity_is_not_signalled_and_the_supersede_yields(tmp_path, sleeper):
    path = sg.singleton_lock_path("role-legacy", str(tmp_path))
    held = _hold(path, f"{sleeper.pid}\n")                   # what an older writer left: the pid alone
    kills = _Kills()
    try:
        with pytest.MonkeyPatch.context() as m:
            m.setattr(sg.os, "kill", kills)
            fh = sg.acquire_singleton_superseding("role-legacy", lock_dir=str(tmp_path), grace_s=0.2, poll_s=0.02)
        assert fh is None
        assert kills.calls == []
        assert sleeper.poll() is None
    finally:
        held.close()


def test_a_verified_holder_is_signalled_term_then_kill(tmp_path, sleeper):
    path = sg.singleton_lock_path("role-live", str(tmp_path))
    held = _hold(path, _identity_record(sleeper.pid))        # the real identity of the process
    kills = _Kills()
    try:
        with pytest.MonkeyPatch.context() as m:
            m.setattr(sg.os, "kill", kills)
            fh = sg.acquire_singleton_superseding("role-live", lock_dir=str(tmp_path), grace_s=0.2, poll_s=0.02)
        assert fh is None                                    # our recorder killed nothing, so the lock stays held
        assert kills.calls == [(sleeper.pid, int(signal.SIGTERM)), (sleeper.pid, int(signal.SIGKILL))]
    finally:
        held.close()


def test_the_identity_is_checked_again_before_sigkill(tmp_path, sleeper):
    path = sg.singleton_lock_path("role-twice", str(tmp_path))
    held = _hold(path, _identity_record(sleeper.pid))
    kills = _Kills()
    real_state = sg._holder_state
    seen = []

    def state(record):                                       # the process is "replaced" after the first look
        seen.append(1)
        return real_state(record) if len(seen) == 1 else "different"

    try:
        with pytest.MonkeyPatch.context() as m:
            m.setattr(sg.os, "kill", kills)
            m.setattr(sg, "_holder_state", state)
            fh = sg.acquire_singleton_superseding("role-twice", lock_dir=str(tmp_path), grace_s=0.2, poll_s=0.02)
        assert fh is not None, "a holder that changed after SIGTERM is a stale lock, taken"
        assert kills.calls == [(sleeper.pid, int(signal.SIGTERM))], "SIGKILL was sent to an unverified pid"
        assert len(seen) >= 2
        fh.close()
    finally:
        held.close()


def test_a_holder_that_is_gone_is_not_signalled(tmp_path):
    done = subprocess.Popen(["true"])
    done.wait(timeout=10)
    path = sg.singleton_lock_path("role-gone", str(tmp_path))
    held = _hold(path, _identity_record(done.pid, "Mon Jan  1 00:00:00 2001", "true"))
    kills = _Kills()
    try:
        with pytest.MonkeyPatch.context() as m:
            m.setattr(sg.os, "kill", kills)
            sg.acquire_singleton_superseding("role-gone", lock_dir=str(tmp_path), grace_s=0.1, poll_s=0.02)
        assert kills.calls == []
    finally:
        held.close()


def test_in_a_test_a_missing_lock_dir_is_refused_not_defaulted_to_the_shared_temp_dir(monkeypatch):
    monkeypatch.delenv("COMPOSEIO_LOCK_DIR", raising=False)
    assert os.environ.get("PYTEST_CURRENT_TEST")
    with pytest.raises(RuntimeError, match="COMPOSEIO_LOCK_DIR"):
        sg.singleton_lock_path("anyrole")
    assert sg.singleton_lock_path("anyrole", "/some/dir") == "/some/dir/composeio-anyrole.lock"
    monkeypatch.setenv("COMPOSEIO_LOCK_DIR", "/env/dir")
    assert sg.singleton_lock_path("anyrole") == "/env/dir/composeio-anyrole.lock"


def test_outside_a_test_a_missing_lock_dir_still_uses_the_system_temp_dir(monkeypatch):
    monkeypatch.delenv("COMPOSEIO_LOCK_DIR", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert sg.singleton_lock_path("anyrole") == os.path.join(tempfile.gettempdir(), "composeio-anyrole.lock")


# ---------------------------------------------------------------------------------------------------------
# A held lock whose record is not written yet is a holder still starting, not a lock with nobody to reap
# ([CXC-IC-SINGLETON-LOCK-RECORD]).  A holder takes the lock and then writes its record; before this change the
# two `ps` runs that name the process sat BETWEEN the two, so a superseder that arrived in that gap read an empty
# file, found "no distinct holder" and yielded without a word (the launcher's restart failed silently).  The
# timing below is made, not waited for: no test here depends on how busy the machine is.
# ---------------------------------------------------------------------------------------------------------
_SLOW_HOLDER = (
    "import sys, time; sys.path.insert(0, %r); import singleton as sg\n"
    "real = sg._ps_field\n"
    "def slow(pid, field):\n"
    "    time.sleep(0.4)\n"
    "    return real(pid, field)\n"
    "sg._ps_field = slow\n"
    "fh = sg.acquire_singleton_reclaiming(%r, %r, poll_s=0.01)\n"
    "time.sleep(60)\n")


def test_a_superseder_that_arrives_while_the_holder_names_itself_still_reaps_it(tmp_path):
    """A holder whose `ps` takes 0.4 s per call (a loaded machine) is superseded all the same."""
    d, role = str(tmp_path), "role-slow-holder"
    child = subprocess.Popen([sys.executable, "-c", _SLOW_HOLDER % (PUBLISHER, role, d)])
    path = sg.singleton_lock_path(role, d)
    try:
        for _ in range(400):                         # until the lock is held: seen, never taken, from outside
            if sg.probe_singleton_path(path)[0]:
                break
            child.poll() is None or pytest.fail("the holder died")
            time.sleep(0.01)
        else:
            pytest.fail("the holder never took the lock")
        fh = sg.acquire_singleton_superseding(role, lock_dir=d, grace_s=3.0, poll_s=0.02)
        assert fh is not None, "a held lock with no record yet was read as 'nobody to reap' and yielded"
        assert child.wait(timeout=10) == -signal.SIGTERM
        fh.close()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)


def test_a_record_that_appears_while_the_superseder_waits_is_used(tmp_path, sleeper):
    d, role = str(tmp_path), "role-late-record"
    path = sg.singleton_lock_path(role, d)
    held = _hold(path, "")                           # the lock is held and the file is empty
    late = threading.Timer(0.3, lambda: (held.write(_identity_record(sleeper.pid, "Mon Jan  1 00:00:00 2001", "x")),
                                         held.flush()))
    late.start()
    try:
        fh = sg.acquire_singleton_superseding(role, lock_dir=d, grace_s=3.0, poll_s=0.02)
        assert fh is not None, "the record written 0.3 s later was never looked for"
        assert sleeper.poll() is None, "the record named a different process: it must not be signalled"
        fh.close()
    finally:
        late.cancel()
        held.close()


def test_a_held_lock_that_never_gets_a_record_ends_the_wait_and_says_so(tmp_path, caplog):
    d, role = str(tmp_path), "role-no-record"
    held = _hold(sg.singleton_lock_path(role, d), "")
    try:
        t0 = time.monotonic()
        with caplog.at_level(logging.WARNING, logger="singleton"):
            fh = sg.acquire_singleton_superseding(role, lock_dir=d, grace_s=0.3, poll_s=0.02)
        elapsed = time.monotonic() - t0
        assert fh is None
        _assert_the_wait_ended_at_its_bound(elapsed, grace_s=0.3, poll_s=0.02)
        assert len([r for r in caplog.records if "names no holder" in r.getMessage()]) == 1
    finally:
        held.close()


def test_the_pids_identity_is_read_before_the_lock_is_taken(tmp_path):
    """No `ps` between the lock and its record: whatever the machine does, the record follows the lock at once."""
    calls = []
    with pytest.MonkeyPatch.context() as m:
        m.setattr(sg, "_OWN_IDENTITY", {})
        real_flock = sg._flock_exclusive_nb
        m.setattr(sg, "_flock_exclusive_nb", lambda fh: (calls.append("lock"), real_flock(fh))[1])
        real_ps = sg._ps_field
        m.setattr(sg, "_ps_field", lambda pid, field: (calls.append("ps"), real_ps(pid, field))[1])
        fh = sg.acquire_singleton("role-order", lock_dir=str(tmp_path))
    try:
        assert fh is not None
        assert calls.index("lock") > max(i for i, c in enumerate(calls) if c == "ps"), calls
    finally:
        fh.close()


# ---------------------------------------------------------------------------------------------------------
# [REQ-IC-SINGLETON-SUPERSEDER-RECORD-WAIT], [REQ-IC-SINGLETON-RECORD-ONE-WRITE] and the wait bound of
# [REQ-IC-SINGLETON-SUPERSEDER-NO-RECORD-LINE].  Nothing below waits for the machine: the holder's delay is
# made by the holder, the write count is a count, and the bound is the code's own (min(grace, 2 s) plus at most
# one poll interval) checked from both sides.
# ---------------------------------------------------------------------------------------------------------
SCHEDULING_MARGIN_S = 1.5    # what a busy machine may add to a bound before the test calls it a breach
CLOCK_SLACK_S = 0.05         # the code times its wait on the wall clock, the test on the monotonic one


def _assert_the_wait_ended_at_its_bound(elapsed: float, grace_s: float, poll_s: float) -> None:
    bound = min(grace_s, 2.0)            # the spec's 2 s, not the code's constant
    assert elapsed >= bound - CLOCK_SLACK_S, f"the superseder gave up after {elapsed:.3f}s, before {bound}s"
    assert elapsed <= bound + poll_s + SCHEDULING_MARGIN_S, f"the wait ran {elapsed:.3f}s, past {bound}s + a poll"


_LATE_HOLDER = (
    "import os, sys, time; sys.path.insert(0, %r); import singleton as sg\n"
    "ident = sg._own_identity()\n"                     # worked out first, as acquire_singleton does
    "record = '%%d\\nstart=%%s\\ncmd=%%s\\n' %% ((os.getpid(),) + tuple(ident))\n"
    "fh = open(%r, 'a+')\n"
    "assert sg._flock_exclusive_nb(fh)\n"                # the shared helper: the one flock call site
    "fh.seek(0); fh.truncate()\n"
    "print('locked', flush=True)\n"                     # the lock is held and the file is EMPTY from here
    "time.sleep(%r)\n"
    "fh.write(record); fh.flush()\n"
    "time.sleep(60)\n")


def test_superseder_waits_for_an_empty_record(tmp_path):
    """A holder takes the lock and delays its record: the superseder meets an EMPTY file, waits for the record, then
    supersedes the holder (it returns the lock, not None).  Goes red when `_await_record` is taken out."""
    d, role = str(tmp_path), "role-late-writer"
    path = sg.singleton_lock_path(role, d)
    child = subprocess.Popen([sys.executable, "-c", _LATE_HOLDER % (PUBLISHER, path, 0.6)],
                             stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "locked"
        assert open(path).read() == "", "the holder must still be without a record when the superseder arrives"
        fh = sg.acquire_singleton_superseding(role, lock_dir=d, grace_s=3.0, poll_s=0.02)
        assert fh is not None, "a held lock with an empty file was read as 'nobody to reap' and yielded"
        assert child.wait(timeout=10) == -signal.SIGTERM, "the holder was not ended once its record was written"
        fh.close()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)
        child.stdout.close()


class _CountingFile:
    """The lock file object, with every call that changes the file recorded in order in `events`."""

    def __init__(self, fh, events):
        self._fh, self._events = fh, events

    def write(self, data):
        self._events.append(("write", data))
        return self._fh.write(data)

    def truncate(self, *args):
        self._events.append(("truncate", None))
        return self._fh.truncate(*args)

    def __getattr__(self, name):
        return getattr(self._fh, name)


def test_the_holder_writes_its_whole_record_in_one_write_straight_after_the_lock(tmp_path):
    """[REQ-IC-SINGLETON-RECORD-ONE-WRITE]: from the lock to the end of acquire_singleton the file is written once, with
    the whole record, and no `ps` run comes between the lock and that write.  A count, not a timing."""
    events = []
    with pytest.MonkeyPatch.context() as m:
        m.setattr(sg, "_OWN_IDENTITY", {})                       # `ps` is run inside this call, so the order is seen
        real_ps, real_flock = sg._ps_field, sg._flock_exclusive_nb
        m.setattr(sg, "_ps_field", lambda pid, field: (events.append(("ps", field)), real_ps(pid, field))[1])
        m.setattr(sg, "_flock_exclusive_nb", lambda fh: (events.append(("lock", None)), real_flock(fh))[1])
        m.setattr(sg, "open", lambda *a, **k: _CountingFile(open(*a, **k), events), raising=False)
        fh = sg.acquire_singleton("role-one-write", lock_dir=str(tmp_path))
    try:
        assert fh is not None
        after_lock = events[[e[0] for e in events].index("lock") + 1:]
        assert [e[0] for e in after_lock] == ["truncate", "write"], after_lock   # no `ps`, one write
        whole = open(sg.singleton_lock_path("role-one-write", str(tmp_path))).read()
        assert after_lock[-1][1] == whole
        assert whole.splitlines()[0] == str(os.getpid()) and len(whole.splitlines()) == 3
    finally:
        fh.close()


def test_the_wait_for_a_record_is_capped_at_two_seconds_whatever_the_grace(tmp_path, caplog):
    """[REQ-IC-SINGLETON-SUPERSEDER-NO-RECORD-LINE]: with grace 3.0 s the wait still ends at min(3.0, 2) s plus a poll."""
    d, role = str(tmp_path), "role-capped"
    held = _hold(sg.singleton_lock_path(role, d), "")
    try:
        t0 = time.monotonic()
        with caplog.at_level(logging.WARNING, logger="singleton"):
            fh = sg.acquire_singleton_superseding(role, lock_dir=d, grace_s=3.0, poll_s=0.05)
        elapsed = time.monotonic() - t0
        assert fh is None
        _assert_the_wait_ended_at_its_bound(elapsed, grace_s=3.0, poll_s=0.05)
        assert elapsed < 3.0, "the grace must not lengthen a wait the cap ends"
    finally:
        held.close()
