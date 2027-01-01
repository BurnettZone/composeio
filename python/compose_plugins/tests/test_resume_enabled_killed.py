"""resume() after the host was killed by SIGKILL (close() never ran), at the subprocess level,
with a REAL host process: a first host process installs and enables the plug-in and is killed;
this process then makes a second host over the same state root and calls resume at once.

What is measured: how long the plug-in's old runner lives after its host died (``run_killed``
returns it), what resume answers while the old
runner still holds the assigned port, what the next call answers, and how many runners remain.

The plug-in is the fixture of test_resume_enabled, plus RESUME_THREAD (a thread of the plug-in's
own code, started by ``start``): ``daemon-busy``, ``daemon-sleep``, ``plain-busy:N``,
``plain-sleep:N`` (a non-daemon thread that runs for N seconds).
"""
from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import psutil
import pytest

from test_resume_enabled import plugin_source, stack
from test_v05_ui_process import free_port, ping_answered
from v03_helpers import D
from wave2_helpers import told, wait_for

TESTS = str(Path(__file__).resolve().parent)

HOST = r'''
import sys, time
from pathlib import Path
tests, root, src, port = sys.argv[1:5]
sys.path.insert(0, tests)
from wave2_helpers import TestHost
from v03_helpers import do_install
from compose_plugins.lifecycle import PluginManager


class H(TestHost):
    def assign_ui_port(self, domain):
        return int(port)


host = H(Path(root), "subprocess")
pm = PluginManager(host)
do_install(pm, Path(src))
print("ENABLING", flush=True)
print("ENABLED " + pm.enable("hello_world", operator="op"), flush=True)
time.sleep(600)
'''

THREADS = '''

def _resume_thread():
    kind = _os.environ.get("RESUME_THREAD", "")
    if not kind:
        return
    what, _, secs = kind.partition(":")
    end = _time.time() + float(secs or 0)

    def work():
        if what.endswith("busy"):
            while what.startswith("daemon") or _time.time() < end:
                pass
        else:
            _time.sleep(10 ** 6 if what.startswith("daemon") else float(secs))
    _th.Thread(target=work, daemon=what.startswith("daemon")).start()
'''


def threaded_source(tmp_path, name, ui):
    src = plugin_source(tmp_path, name, ui=ui)
    plugin = src / "hello_world" / "plugin.py"
    text = plugin.read_text()
    assert text.count("        _record(self)\n") == 1
    plugin.write_text(text.replace("        _record(self)\n",
                                   "        _record(self)\n        _resume_thread()\n") + THREADS)
    return src


def runners(marker: str) -> "list[psutil.Process]":
    """Every live runner process of the machine that carries this test's marker."""
    out = []
    for p in psutil.process_iter(["pid"]):
        try:
            if any("compose_plugins._child" in a for a in p.cmdline()) and \
                    p.environ().get("RESUME_TEST_ID") == marker and \
                    p.status() != psutil.STATUS_ZOMBIE:
                out.append(p)
        except psutil.Error:
            pass
    return out


def run_killed(tmp_path, *, ui, env=None, kill_while_starting=False, marker, port=None):
    """Start a host process, enable the plug-in in it, kill it with SIGKILL. Returns
    (root, port, old runner pid, seconds the old runner lived after the kill or None, killed_at)."""
    port = port or free_port()
    root = Path(tmp_path) / "state"
    src = threaded_source(tmp_path, "src", ui)
    penv = dict(os.environ, RESUME_TEST_ID=marker, **(env or {}))
    host = subprocess.Popen([sys.executable, "-c", HOST, TESTS, str(root), str(src), str(port)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=penv)
    try:
        want = "ENABLING" if kill_while_starting else "ENABLED running"
        end, line = time.time() + 60, ""
        while want not in line and time.time() < end:
            if select.select([host.stdout], [], [], 0.2)[0]:
                line = host.stdout.readline()
                assert line, f"the host process ended: {host.stderr.read()[-500:]}"
        assert want in line, f"host said {line!r}"
        if kill_while_starting:
            assert wait_for(lambda: bool(runners(marker)), 10)
            time.sleep(0.5)                      # the plug-in's start is under way
        old = runners(marker)
        assert len(old) == 1, old
        old_pid = old[0].pid
        t0 = time.monotonic()
        os.kill(host.pid, signal.SIGKILL)
        host.wait(10)
    finally:
        if host.poll() is None:
            host.kill()
            host.wait(10)
    return root, port, old_pid, t0


def lifetime(old_pid, t0, limit=30.0):
    """Seconds from the kill until the old runner is gone (None if it outlived ``limit``)."""
    while time.monotonic() - t0 < limit:
        try:
            p = psutil.Process(old_pid)
            if p.status() == psutil.STATUS_ZOMBIE:
                break
        except psutil.NoSuchProcess:
            break
        time.sleep(0.02)
    else:
        return None
    return time.monotonic() - t0


@pytest.fixture
def marker(monkeypatch):
    m = uuid.uuid4().hex
    monkeypatch.setenv("RESUME_TEST_ID", m)
    yield m
    for p in runners(m):                           # a plug-in that outlived its test
        try:
            p.kill()
        except psutil.Error:
            pass


def second_host(root, port):
    host, pm = stack(root, "subprocess", [port] * 3)
    return host, pm


# =========================================================================== #
# one runner remains; the old one ends by itself when its link closes
# =========================================================================== #
@pytest.mark.parametrize("ui", [True, False], ids=["ui", "noui"])
@pytest.mark.parametrize("thread", ["", "daemon-busy", "daemon-sleep"],
                         ids=["idle", "busy-daemon-thread", "sleeping-daemon-thread"])
def test_the_old_runner_ends_by_itself_after_the_host_is_killed_and_one_runs_after_resume(
        tmp_path, marker, ui, thread):
    root, port, old_pid, t0 = run_killed(tmp_path, ui=ui, marker=marker,
                                         env={"RESUME_THREAD": thread} if thread else None)
    host, pm = second_host(root, port)
    assert pm.state(D) == "enabled"
    status = pm.resume(D)                                  # at once: the old one may still be there
    if status.startswith("failed("):                      # the port was still held
        assert ui and "Address already in use" in status, status
        assert lifetime(old_pid, t0) is not None
        status = pm.resume(D)
    assert status == "running", status
    gone = lifetime(old_pid, t0, limit=10.0)
    assert gone is not None and gone < 10.0, "the old runner is still there 10 s after the kill"
    assert ping_answered(host, D)
    assert [p.pid for p in runners(marker)] == [pm.running(D).pid]


@pytest.mark.parametrize("ui", [True, False], ids=["ui", "noui"])
def test_a_runner_whose_start_is_still_sleeping_when_its_host_dies_ends_when_the_start_returns(
        tmp_path, marker, ui):
    root, port, old_pid, t0 = run_killed(tmp_path, ui=ui, marker=marker, kill_while_starting=True,
                                         env={"RESUME_SLOW": "3"})
    gone = lifetime(old_pid, t0, limit=20.0)
    assert gone is not None and gone < 10.0, gone
    host, pm = second_host(root, port)
    assert pm.resume(D) == "running"
    assert [p.pid for p in runners(marker)] == [pm.running(D).pid]


# =========================================================================== #
# the old runner still holds the port: the new start fails with that reason
# =========================================================================== #
def test_while_the_old_runner_holds_the_port_resume_fails_with_that_reason_and_a_second_call_runs(
        tmp_path, marker):
    # the plug-in's own thread keeps the old runner alive for 6 s after its link closed
    root, port, old_pid, t0 = run_killed(tmp_path, ui=True, marker=marker,
                                         env={"RESUME_THREAD": "plain-sleep:6"})
    host, pm = second_host(root, port)
    status = pm.resume(D)
    assert status.startswith("failed(") and "Address already in use" in status, status
    assert str(port) in status
    told(pm)
    assert pm.record(D)["state"] == "enabled" and host.statuses[-1] == (D, status)
    assert host.assigned == [port], "the library chose no other port"
    assert pm.instantiations == 1
    assert [p.pid for p in runners(marker)] == [old_pid], "the failed start left a second process"
    gone = lifetime(old_pid, t0, limit=20.0)
    assert gone is not None
    assert pm.resume(D) == "running"                      # the host may call again
    assert host.assigned == [port, port]
    time.sleep(10)
    assert [p.pid for p in runners(marker)] == [pm.running(D).pid]


def test_a_second_runner_without_a_port_is_not_refused_so_two_live_until_the_old_one_ends(
        tmp_path, marker):
    """Without a ui nothing refuses a second copy: for as long as the old runner lives, two do;
    after it ends, exactly one remains."""
    root, port, old_pid, t0 = run_killed(tmp_path, ui=False, marker=marker,
                                         env={"RESUME_THREAD": "plain-sleep:6"})
    host, pm = second_host(root, port)
    assert pm.resume(D) == "running"
    assert len(runners(marker)) == 2 or lifetime(old_pid, t0, 0.01) is not None
    gone = lifetime(old_pid, t0, limit=20.0)
    assert gone is not None
    time.sleep(1)
    assert [p.pid for p in runners(marker)] == [pm.running(D).pid]
