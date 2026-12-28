"""PluginManager.resume(domain): start a plug-in the operator already enabled, after the
host process restarted, without a click and without a false record (library 0.5.x).

A restart here is a SECOND PluginManager over the same state root, made after the first one
was closed (``closed``) or dropped without close (``dropped``: what the end of a host
process does, sockets shut, module holders gone). The tests of the host that is killed by
SIGKILL, with a real host process, are in test_resume_enabled_killed.py.

The plug-in is the ``ui_probe`` fixture of test_v05_ui_process (hello-world v1 whose start
binds the assigned port), with two switches read from the environment by its start:
RESUME_BOOM raises, RESUME_SLOW sleeps that many seconds.
"""
from __future__ import annotations

import socket
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from test_v05_ui_process import UiHost, _make, free_port, ping_answered
from v03_helpers import D, do_install
from wave2_helpers import MADE, told, wait_for

from compose_plugins.errors import PluginContractRefusal
from compose_plugins.lifecycle import ALLOWED, OPERATIONS, _HOLDERS, PluginManager, TransitionRefused

LEVELS = ["inprocess", "subprocess"]
HOW = ["closed", "dropped"]

_SWITCHES = ('        if _os.environ.get("RESUME_BOOM"):\n'
             '            raise RuntimeError("boom at start")\n'
             '        if _os.environ.get("RESUME_EXIT"):\n'
             '            raise SystemExit("needs a newer thing")\n'
             '        if _os.environ.get("RESUME_INTERRUPT"):\n'
             '            raise KeyboardInterrupt\n'
             '        if _os.environ.get("RESUME_SLOW"):\n'
             '            _time.sleep(float(_os.environ["RESUME_SLOW"]))\n')


def plugin_source(tmp_path, name, *, ui=True):
    src = _make(tmp_path, name, ui=None if not ui else {"port_arg": "--port {port}",
                                                        "ui_path": "/", "health_path": "/healthz"})
    plugin = src / "hello_world" / "plugin.py"
    text = plugin.read_text()
    assert text.count("        _record(self)\n") == 1
    text = text.replace("        _record(self)\n", "        _record(self)\n" + _SWITCHES)
    for old, new in (
            ("    def stop(self):\n", "    def stop(self):\n"
             '        if _os.environ.get("RESUME_STOPEXIT"):\n'
             '            raise (SystemExit("no stop") if _os.environ["RESUME_STOPEXIT"] == "exit"'
             ' else RuntimeError("no stop"))\n'),
            ("    def health_reason(self):\n", "    def health_reason(self):\n"
             '        if _os.environ.get("RESUME_HEALTH"):\n'
             '            raise RuntimeError("health boom")\n')):
        assert text.count(old) == 1
        text = text.replace(old, new)
    plugin.write_text(text)
    return src


class Host(UiHost):
    """The ui host; ``assign_calls`` counts the launches it was asked a port for."""

    __test__ = False

    def __init__(self, root, level, ports=()):
        super().__init__(root, level, ports)
        self.assign_calls = 0

    def assign_ui_port(self, domain):
        self.assign_calls += 1
        return super().assign_ui_port(domain)


class RaisingPortHost(Host):
    __test__ = False

    def assign_ui_port(self, domain):
        self.assign_calls += 1
        raise RuntimeError("port table unreachable")


def stack(root, level, ports=(), cls=Host):
    host = cls(root, level, ports)
    pm = PluginManager(host)
    MADE.append(pm)
    return host, pm


def end_of_host(pm):
    """What the end of a host process does to the plug-in: its link is shut (the runner
    sees EOF and ends by itself), and the process holds no module any more."""
    MADE.remove(pm)
    for run in list(pm._running.values()):
        if run.level == "subprocess":
            run._stopping = True
            run.sock.shutdown(socket.SHUT_RDWR)
            run._close()
        else:
            run._stop.set()
    for key in [k for k, v in _HOLDERS.items() if v[0] == id(pm)]:
        del _HOLDERS[key]
    for name in [n for n in sys.modules if n == "hello_world" or n.startswith("hello_world.")]:
        del sys.modules[name]
    pm._running.clear()


def enabled_host(tmp_path, level, how, *, ui=True, ports=(), cls=Host, second_level=None):
    """A first host that installed and enabled the plug-in and then ended as ``how`` says;
    returns (second host, second manager) over the same state root. Nothing of the second
    host is running."""
    root = Path(tmp_path) / "state"
    host1, pm1 = stack(root, level)
    do_install(pm1, plugin_source(tmp_path, "src", ui=ui))
    assert pm1.enable(D, operator="op") == "running"
    (pm1.close if how == "closed" else (lambda: end_of_host(pm1)))()
    if how == "dropped" and level == "subprocess":
        assert wait_for(lambda: not children(), 10), "the first host's runner did not end"
    return stack(root, second_level or level, ports, cls)


def children() -> "list[psutil.Process]":
    out = []
    for ch in psutil.Process().children(recursive=True):
        try:
            if any("compose_plugins._child" in a for a in ch.cmdline()) and ch.is_running() \
                    and ch.status() != psutil.STATUS_ZOMBIE:
                out.append(ch)
        except psutil.Error:
            pass
    return out


def files(root) -> dict:
    """Every file of the state root, by bytes (bytecode caches excepted)."""
    root = Path(root)
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and "__pycache__" not in p.parts}


def untouched(host, before):
    after = files(host.state_root)
    assert after.keys() == before.keys(), (set(after) ^ set(before))
    assert [k for k in before if after[k] != before[k]] == []


def stored_log(host, name):
    p = Path(host.state_root) / name
    return p.read_bytes() if p.exists() else b""


# =========================================================================== #
# only for an enabled record
# =========================================================================== #
def test_the_operations_are_unchanged_and_resume_is_none_of_them():
    assert OPERATIONS == ("install", "configure", "enable", "disable", "upgrade", "uninstall")
    assert ALLOWED["enable"] == frozenset({"installed", "disabled"})
    assert ALLOWED["disable"] == frozenset({"enabled"})
    assert "resume" not in ALLOWED


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("state", ["available", "installed", "disabled", "uninstalled"])
def test_resume_of_any_other_state_names_it_and_changes_nothing(tmp_path, level, state):
    host, pm = stack(Path(tmp_path) / "state", level)
    if state != "available":
        do_install(pm, plugin_source(tmp_path, "src"))
    if state == "disabled":
        pm.enable(D, operator="op")
        pm.disable(D, operator="op")
    if state == "uninstalled":
        pm.uninstall(D, operator="op")
    assert pm.state(D) == state
    before = files(host.state_root)
    told(pm)
    statuses, assigned = list(host.statuses), host.assign_calls
    with pytest.raises(TransitionRefused) as ei:
        pm.resume(D)
    assert repr(state) in str(ei.value) and ei.value.state == state
    assert pm.state(D) == state and pm.running(D) is None
    untouched(host, before)
    assert (host.statuses, host.assign_calls, pm.instantiations) == (statuses, assigned, 0 if state != "disabled" else 1)
    assert host.gate_calls == [] or state != "available"


# =========================================================================== #
# restart: the goal
# =========================================================================== #
@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("ui", [True, False], ids=["ui", "noui"])
@pytest.mark.parametrize("level", LEVELS)
def test_resume_runs_a_plugin_enabled_before_the_restart_with_no_consent_and_no_write(
        tmp_path, level, ui, how):
    host, pm = enabled_host(tmp_path, level, how, ui=ui, ports=[free_port()])
    assert pm.state(D) == "enabled" and pm.status(D) == "stopped"   # nothing runs yet
    before = files(host.state_root)
    assert pm.resume(D) == "running"
    assert pm.status(D) == "running" and (D, "running") in host.statuses
    assert ping_answered(host, D), "the resumed plug-in does not answer"
    assert host.gate_calls == [] and pm.instantiations == 1
    assert host.assign_calls == (1 if ui and level == "subprocess" else 0)
    untouched(host, before)                                      # success
    assert pm.record(D)["state"] == "enabled"
    if level == "subprocess":
        assert [c.pid for c in children()] == [pm.running(D).pid]
    pm.disable(D, operator="op")                                 # after any start
    assert pm.state(D) == "disabled" and pm.status(D) == "stopped"
    if level == "subprocess":
        assert wait_for(lambda: not children(), 10)


def test_resume_runs_at_the_level_the_host_chooses_now_and_writes_nothing_about_it(tmp_path):
    host, pm = enabled_host(tmp_path, "inprocess", "closed", ui=False, second_level="subprocess")
    before = files(host.state_root)
    assert pm.resume(D) == "running"
    assert pm.running(D).level == "subprocess" and pm.record(D)["runs_as"] == "inprocess"
    untouched(host, before)


# =========================================================================== #
# already started in this manager; the lock covers the whole call
# =========================================================================== #
@pytest.mark.parametrize("level", LEVELS)
def test_resume_of_a_plugin_started_in_this_manager_returns_its_status_and_does_nothing(
        tmp_path, level):
    host, pm = stack(Path(tmp_path) / "state", level)
    do_install(pm, plugin_source(tmp_path, "src"))
    pm.enable(D, operator="op")
    told(pm)
    run, statuses, assigned = pm.running(D), list(host.statuses), host.assign_calls
    before = files(host.state_root)
    assert pm.resume(D) == "running" and pm.resume(D) == "running"
    assert pm.running(D) is run and pm.instantiations == 1
    assert host.statuses == statuses and host.assign_calls == assigned
    untouched(host, before)


@pytest.mark.parametrize("level", LEVELS)
def test_two_calls_at_once_start_one_process(tmp_path, level, monkeypatch):
    host, pm = enabled_host(tmp_path, level, "closed", ui=False)
    monkeypatch.setenv("RESUME_SLOW", "1.0")      # a start slow enough to overlap
    gate, got = threading.Barrier(2), []

    def call():
        gate.wait()
        got.append(pm.resume(D))
    threads = [threading.Thread(target=call) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert got == ["running", "running"]
    assert pm.instantiations == 1
    told(pm)
    assert host.statuses.count((D, "running")) == 1
    if level == "subprocess":
        assert [c.pid for c in children()] == [pm.running(D).pid]


def test_the_lock_is_the_domains_own_so_another_domain_is_not_held_up(tmp_path):
    root = Path(tmp_path) / "state"
    host1, pm1 = stack(root, "inprocess")
    other = "sibling_one"
    for domain, src in ((D, plugin_source(tmp_path, "src", ui=False)),
                        (other, _make(tmp_path, "sib", domain=other, ui=None))):
        do_install(pm1, src)
        pm1.enable(domain, operator="op")
    pm1.close()
    host, pm = stack(root, "inprocess")
    seen = {}
    with pm._lock(D):                               # D's lock is held by someone else
        t = threading.Thread(target=lambda: seen.setdefault(D, pm.resume(D)))
        t.start()
        t.join(0.5)
        assert t.is_alive() and seen == {}, "resume did not wait for the domain's lock"
        assert pm.resume(other) == "running", "another domain was held up by D's lock"
        assert pm.instantiations == 1
    t.join(30)
    assert seen == {D: "running"} and pm.instantiations == 2


# =========================================================================== #
# the same checks as enable
# =========================================================================== #
def plant_drift(pm):
    rec = pm.record(D)
    rec["manifest"]["config_schema"]["properties"]["greeting"]["default"] = "changed"
    pm.installs.put(D, rec)


def plant_import_error(pm):
    (pm._code_root(pm.record(D)) / "hello_world" / "plugin.py").write_text("def broken(:\n")


def plant_bad_config(pm):
    pm.configs.put(D, {"greeting": 7})


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("plant,needle", [(plant_drift, "drift"), (plant_import_error, "resolve")],
                         ids=["drift", "import-error"])
def test_resume_runs_the_drift_and_import_checks_as_enable_does(tmp_path, level, how, plant,
                                                                needle):
    host, pm = enabled_host(tmp_path, level, how, ui=False)
    plant(pm)
    before = files(host.state_root)
    status = pm.resume(D)                          # does not raise
    assert status.startswith("failed(") and needle in status, status
    told(pm)
    assert pm.status(D) == status and host.statuses[-1] == (D, status)
    assert pm.running(D) is None and pm.instantiations == 0
    assert pm.state(D) == "enabled"
    untouched(host, before)


@pytest.mark.parametrize("level", LEVELS)
def test_resume_parks_a_bad_configuration_as_enable_does_and_writes_nothing(tmp_path, level):
    host, pm = enabled_host(tmp_path, level, "closed", ui=True)
    plant_bad_config(pm)
    before = files(host.state_root)
    status = pm.resume(D)
    assert status.startswith("parked(config:greeting:"), status
    told(pm)
    assert pm.status(D) == status and host.statuses[-1] == (D, status)
    assert pm.running(D) is None and pm.instantiations == 0 and pm.state(D) == "enabled"
    untouched(host, before)


def test_resume_asks_the_host_for_the_ui_port_once_and_the_plugin_serves_it(tmp_path):
    port = free_port()
    host, pm = enabled_host(tmp_path, "subprocess", "closed", ui=True, ports=[port])
    assert pm.resume(D) == "running"
    assert host.assigned == [port] and pm.ui_port(D) == port and pm.ui_state(D) == "running"
    assert wait_for(lambda: not _free(port), 10), "the plug-in does not serve the assigned port"


def _free(port) -> bool:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def test_resume_at_the_inprocess_level_asks_for_no_port(tmp_path):
    host, pm = enabled_host(tmp_path, "inprocess", "closed", ui=True)
    assert pm.resume(D) == "running" and host.assign_calls == 0 and pm.ui_port(D) is None


# =========================================================================== #
# a start that fails does not raise; the record stays enabled
# =========================================================================== #
def fail_cases():
    # (id, level, ui, how to arrange, needle in the reason)
    return [
        ("drift-inprocess", "inprocess", False, "drift", "drift"),
        ("drift-subprocess", "subprocess", False, "drift", "drift"),
        ("import-inprocess", "inprocess", False, "import", "resolve"),
        ("import-subprocess", "subprocess", False, "import", "resolve"),
        ("port-zero", "subprocess", True, "port0", "assign_ui_port"),
        ("port-none", "subprocess", True, "portnone", "assign_ui_port"),
        ("port-host-raises", "subprocess", True, "portraises", "port table"),
        ("port-taken", "subprocess", True, "taken", "Address already in use"),
        ("start-raises-inprocess", "inprocess", False, "boom", "boom at start"),
        ("start-raises-subprocess", "subprocess", False, "boom", "boom at start"),
    ]


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("case", fail_cases(), ids=[c[0] for c in fail_cases()])
def test_a_failed_start_is_failed_status_with_the_record_enabled_and_nothing_written(
        tmp_path, monkeypatch, case, how):
    _id, level, ui, kind, needle = case
    taken = socket.socket()
    port = free_port()
    cls = RaisingPortHost if kind == "portraises" else Host
    ports = {"port0": [0], "portnone": [None], "taken": [port]}.get(kind, [free_port()])
    host, pm = enabled_host(tmp_path, level, how, ui=ui, ports=ports, cls=cls)
    try:
        if kind == "drift":
            plant_drift(pm)
        elif kind == "import":
            plant_import_error(pm)
        elif kind == "boom":
            monkeypatch.setenv("RESUME_BOOM", "1")
        elif kind == "taken":
            taken.bind(("127.0.0.1", port))
            taken.listen(1)
        before = files(host.state_root)
        status = pm.resume(D)                                      # never raises for these
        assert status.startswith("failed(") and needle in status, status
        assert pm.state(D) == "enabled" and pm.record(D)["state"] == "enabled"
        told(pm)
        assert pm.status(D) == status and host.statuses[-1] == (D, status)
        untouched(host, before)
        if level == "subprocess" and kind != "boom":
            assert wait_for(lambda: not children(), 10), "a failed start left a process"
        if level == "inprocess" and kind in ("drift", "import"):
            # an in-process attempt is undone as enable undoes it
            assert D not in pm._loaded and "hello_world" not in sys.modules
            assert not [k for k, v in _HOLDERS.items() if v == pm._key(D)]
    finally:
        taken.close()


# =========================================================================== #
# after a failure resume may be called again; the library never retries
# =========================================================================== #
@pytest.mark.parametrize("level", LEVELS)
def test_after_a_failed_start_resume_may_be_called_again_and_works_once_the_cause_is_gone(
        tmp_path, monkeypatch, level):
    host, pm = enabled_host(tmp_path, level, "closed", ui=(level == "subprocess"),
                            ports=[free_port(), free_port()])
    monkeypatch.setenv("RESUME_BOOM", "1")
    first = pm.resume(D)
    assert first.startswith("failed(") and "boom at start" in first
    again = pm.resume(D)                                 # still failing: again, not "already"
    told(pm)
    assert again.startswith("failed(") and [s for _, s in host.statuses].count(again) >= 1
    assert pm.instantiations == 2
    monkeypatch.delenv("RESUME_BOOM")
    before = files(host.state_root)
    assert pm.resume(D) == "running"
    assert ping_answered(host, D) and pm.instantiations == 3
    untouched(host, before)
    if level == "subprocess":
        assert [c.pid for c in children()] == [pm.running(D).pid]


@pytest.mark.parametrize("level", LEVELS)
def test_the_library_never_retries_a_failed_resume_by_itself(tmp_path, monkeypatch, level):
    host, pm = enabled_host(tmp_path, level, "closed", ui=False)
    monkeypatch.setenv("RESUME_BOOM", "1")
    assert pm.resume(D).startswith("failed(")
    told(pm)
    mark = (pm.instantiations, list(host.statuses), host.assign_calls)
    monkeypatch.delenv("RESUME_BOOM")      # the cause is gone; only a call can start it
    pm.tick()
    time.sleep(2.0)
    assert (pm.instantiations, list(host.statuses), host.assign_calls) == mark
    assert pm.status(D).startswith("failed(")


# =========================================================================== #
# disable works after a failed resume
# =========================================================================== #
@pytest.mark.parametrize("kind", ["boom", "drift"])
@pytest.mark.parametrize("level", LEVELS)
def test_disable_works_after_a_failed_resume_and_enable_after_that(tmp_path, monkeypatch, level,
                                                                   kind):
    host, pm = enabled_host(tmp_path, level, "closed", ui=False)
    if kind == "boom":
        monkeypatch.setenv("RESUME_BOOM", "1")
    else:
        plant_drift(pm)
    assert pm.resume(D).startswith("failed(")
    assert pm.disable(D, operator="op") == "stopped"
    assert pm.state(D) == "disabled" and pm.running(D) is None
    if level == "subprocess":
        assert wait_for(lambda: not children(), 10)
    if kind == "boom":
        monkeypatch.delenv("RESUME_BOOM")
        assert pm.enable(D, operator="op") == "running"


# =========================================================================== #
# the old behaviour stays
# =========================================================================== #
@pytest.mark.parametrize("level", LEVELS)
def test_enable_of_an_enabled_record_is_still_refused(tmp_path, level):
    host, pm = enabled_host(tmp_path, level, "closed", ui=False)
    with pytest.raises(TransitionRefused):
        pm.enable(D, operator="op")
    assert pm.state(D) == "enabled" and pm.running(D) is None


def test_a_failed_check_of_enable_still_raises_and_writes_nothing(tmp_path):
    host, pm = stack(Path(tmp_path) / "state", "inprocess")
    do_install(pm, plugin_source(tmp_path, "src", ui=False))
    plant_drift(pm)
    before = files(host.state_root)
    with pytest.raises(PluginContractRefusal):
        pm.enable(D, operator="op")
    assert pm.state(D) == "installed"
    untouched(host, before)
