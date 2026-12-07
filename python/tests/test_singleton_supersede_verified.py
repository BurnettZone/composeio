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
