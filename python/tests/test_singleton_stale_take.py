"""The stale take never removes a lock a live, verified holder owns; an old launcher is named, not signalled;
the missing-lock-dir refusal is logged once and never swallowed.

WHY.  `acquire_singleton_superseding` decides a recorded holder is "not the process that wrote the lock" and then
replaces the lock file.  Two things went wrong with that replacement (review of the first fix):

  * it never looked again: between the decision and the replacement a NEW instance could take the lock and write a
    valid record, and the replacement removed that live holder's file, so two instances ran (the doubled relay the
    singleton exists to stop);
  * two takers racing the same stale lock each removed the other's fresh file.

The rule these tests hold: a replacement is made under a guard, only after the record is read AGAIN and is still the
one judged stale; a record that now names a live, verified process is never replaced; exactly ONE of any number of
racing takers ends with the lock.

Also here: a live holder with an old one-line lock (an older launcher) is never signalled, and the one log line
names its pid and command line and says what the user can do; and `singleton_lock_path`'s refusal in a test (no lock
dir) is logged once with what to set, and the three callers re-raise it instead of swallowing it.

No Python process is signalled by any test here: `os.kill` is replaced by a recorder, and the holders that are real
processes (a `sleep`, a python holder) are stopped by closing their stdin or by their own pid.
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir))
PUBLISHER = os.path.join(ROOT, "compose_projects", "intelligence", "publisher")
LAUNCHER = os.path.join(ROOT, "compose_projects", "intelligence", "launcher")
if PUBLISHER not in sys.path:
    sys.path.insert(0, PUBLISHER)
import singleton as sg  # noqa: E402

OLD = "Mon Jan  1 00:00:00 2001"


def _ps(pid: int, field: str) -> str:
    out = subprocess.run(["ps", "-ww", "-o", f"{field}=", "-p", str(pid)], capture_output=True, text=True,
                         timeout=10, env=dict(os.environ, LC_ALL="C"))
    return out.stdout.strip()


def _record(pid: int, start: str | None = None, cmd: str | None = None) -> str:
    return (f"{pid}\nstart={start if start is not None else _ps(pid, 'lstart')}\n"
            f"cmd={cmd if cmd is not None else _ps(pid, 'command')}\n")


def _hold(path: str, record: str):
    fh = open(path, "a+")
    assert sg._flock_exclusive_nb(fh)
    fh.seek(0)
    fh.truncate()
    fh.write(record)
    fh.flush()
    return fh


class _Kills:
    def __init__(self):
        self.calls: list[tuple[int, int]] = []

    def __call__(self, pid, sig):
        if sig != 0:
            self.calls.append((pid, int(sig)))


@pytest.fixture
def sleeper():
    proc = subprocess.Popen(["sleep", "300"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    yield proc
    if proc.poll() is None:
        assert _ps(proc.pid, "command").startswith("sleep")
        os.kill(proc.pid, signal.SIGTERM)
    proc.wait(timeout=10)


@pytest.fixture
def real_holder(tmp_path):
    """A second PYTHON process that really takes the singleton through `acquire_singleton` (so its record is the
    real one).  It exits by itself when its stdin is closed; nothing signals it."""
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import singleton as sg\n"
            "fh = sg.acquire_singleton(sys.argv[2], sys.argv[3])\n"
            "print('held' if fh else 'no', flush=True)\n"
            "sys.stdin.read()\n")
    procs = []

    def start(name: str):
        p = subprocess.Popen([sys.executable, "-c", code, PUBLISHER, name, str(tmp_path)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
        procs.append(p)
        assert p.stdout.readline().strip() == "held"
        return p

    yield start
    for p in procs:
        p.stdin.close()
        p.wait(timeout=20)


def test_a_stale_take_never_removes_a_lock_a_live_verified_holder_owns(tmp_path, real_holder):
    """The caller judged the record 'different' a moment ago; by the time of the take, a REAL second process holds
    the lock with its true record.  Nothing is removed, nothing signalled, no second holder."""
    name = "role-live-owner"
    holder = real_holder(name)
    path = sg.singleton_lock_path(name, str(tmp_path))
    before = (os.stat(path).st_ino, open(path).read())
    real_state, calls, kills = sg._holder_state, [], _Kills()

    def state(record):                       # the first look (before the holder 'appeared') says: stale
        calls.append(1)
        return "different" if len(calls) == 1 else real_state(record)

    with pytest.MonkeyPatch.context() as m:
        m.setattr(sg.os, "kill", kills)
        m.setattr(sg, "_holder_state", state)
        fh = sg.acquire_singleton_superseding(name, lock_dir=str(tmp_path), grace_s=0.2, poll_s=0.02)
    assert fh is None, "a live verified holder's lock was taken: two instances"
    assert (os.stat(path).st_ino, open(path).read()) == before, "the holder's lock file was replaced"
    assert kills.calls == []
    assert holder.poll() is None
    assert sg.probe_singleton_path(path) == (True, holder.pid)


def test_two_racing_takers_of_a_stale_lock_end_with_exactly_one_holder(tmp_path, sleeper):
    """Two new instances race the same stale lock (a held flock whose record names a recycled pid).  Exactly one
    gets the lock; the other yields.  Repeated, because the unguarded take failed only on some interleavings."""
    for i in range(40):
        d = tmp_path / f"r{i}"
        d.mkdir()
        path = sg.singleton_lock_path("role-race", str(d))
        held = _hold(path, _record(sleeper.pid, OLD, "/usr/bin/python3 launcher.py"))
        gate, got = threading.Barrier(2), []

        def taker():
            gate.wait(timeout=10)
            got.append(sg.acquire_singleton_superseding("role-race", lock_dir=str(d), grace_s=0.2, poll_s=0.01))

        threads = [threading.Thread(target=taker) for _ in range(2)]
        with pytest.MonkeyPatch.context() as m:
            m.setattr(sg.os, "kill", _Kills())
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
        holders = [fh for fh in got if fh is not None]
        try:
            assert len(got) == 2
            assert len(holders) == 1, f"round {i}: {len(holders)} holders after the race"
            assert open(path).read().splitlines()[0] == str(os.getpid())
        finally:
            for fh in holders:
                fh.close()
            held.close()
        assert sleeper.poll() is None


def test_a_live_old_launcher_is_named_in_one_clear_line_and_not_signalled(tmp_path, sleeper, caplog):
    """Case (c): a live older version holds the singleton with a one-line (pid only) lock.  It cannot be verified,
    so it is not signalled; ONE line names its pid and command line, says it is an older version and what to do."""
    path = sg.singleton_lock_path("role-old-launcher", str(tmp_path))
    held = _hold(path, f"{sleeper.pid}\n")
    kills = _Kills()
    try:
        with pytest.MonkeyPatch.context() as m:
            m.setattr(sg.os, "kill", kills)
            with caplog.at_level(logging.WARNING, logger="singleton"):
                for _ in range(2):                           # asked twice: said once
                    assert sg.acquire_singleton_superseding("role-old-launcher", lock_dir=str(tmp_path),
                                                            grace_s=0.1, poll_s=0.02) is None
        lines = [r.getMessage() for r in caplog.records if r.name == "singleton"]
        assert len(lines) == 1, lines
        line = lines[0]
        assert str(sleeper.pid) in line
        assert "sleep 300" in line, "the command line of the holder is not named"
        assert "older version" in line
        assert "close" in line.lower(), "the line does not say what the user can do"
        assert kills.calls == []
        assert sleeper.poll() is None
    finally:
        held.close()


# ---- the missing-lock-dir refusal: logged once with what to set, never swallowed --------------------------------

@pytest.fixture
def no_lock_dir(monkeypatch):
    monkeypatch.delenv("COMPOSEIO_LOCK_DIR", raising=False)
    sg._LOGGED.clear()


def _refusal_lines(caplog):
    return [r.getMessage() for r in caplog.records if "COMPOSEIO_LOCK_DIR" in r.getMessage()]


def test_the_refusal_is_logged_once_with_what_to_set(no_lock_dir, caplog):
    with caplog.at_level(logging.WARNING, logger="singleton"):
        for _ in range(3):
            with pytest.raises(RuntimeError, match="COMPOSEIO_LOCK_DIR"):
                sg.singleton_lock_path("anyrole")
    lines = _refusal_lines(caplog)
    assert len(lines) == 1, lines
    assert "set COMPOSEIO_LOCK_DIR" in lines[0]


def test_the_surface_caller_does_not_swallow_the_refusal(no_lock_dir, caplog):
    from composeio import app_singleton
    mod = app_singleton._singleton_module()
    mod._LOGGED.clear()
    with caplog.at_level(logging.WARNING, logger="singleton"):
        with pytest.raises(RuntimeError, match="COMPOSEIO_LOCK_DIR"):
            app_singleton.acquire_surface_singleton("stale-take-app", supersede=True)
        with pytest.raises(RuntimeError, match="COMPOSEIO_LOCK_DIR"):
            app_singleton.acquire_surface_singleton("stale-take-app", supersede=False)
    assert len(_refusal_lines(caplog)) == 1


def test_the_terminal_widget_caller_does_not_swallow_the_refusal(no_lock_dir, caplog):
    from composeio.render.widgets.terminal import TerminalWidget
    me = SimpleNamespace(intelligence_id="stale-take-term", _singleton_lock="untouched")
    with caplog.at_level(logging.WARNING, logger="singleton"):
        with pytest.raises(RuntimeError, match="COMPOSEIO_LOCK_DIR"):
            TerminalWidget._acquire_singleton(me)
    assert me._singleton_lock == "untouched"
    assert len(_refusal_lines(caplog)) == 1


def test_the_launcher_caller_logs_what_to_set_and_does_not_swallow_the_refusal(no_lock_dir, monkeypatch):
    monkeypatch.syspath_prepend(LAUNCHER)
    import launcher
    logged = []
    me = SimpleNamespace(id="stale-take-launcher", _singleton_lock="untouched", _log=logged.append)
    with pytest.raises(RuntimeError, match="COMPOSEIO_LOCK_DIR"):
        launcher.Launcher._take_singleton(me)
    assert me._singleton_lock == "untouched"
    assert len(logged) == 1 and "set COMPOSEIO_LOCK_DIR" in logged[0]


def test_the_launcher_still_launches_when_the_lock_cannot_be_taken_for_another_reason(tmp_path, monkeypatch):
    """Only the refusal is loud; any other fault in the lock stays best-effort as before."""
    monkeypatch.syspath_prepend(LAUNCHER)
    monkeypatch.setenv("COMPOSEIO_LOCK_DIR", str(tmp_path))
    import launcher
    logged = []
    me = SimpleNamespace(id="stale-take-launcher-2", _singleton_lock="untouched", _log=logged.append)
    monkeypatch.setattr(sg, "acquire_singleton_superseding", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    launcher.Launcher._take_singleton(me)
    assert me._singleton_lock is None
    assert any("skipped" in line for line in logged)
