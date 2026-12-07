"""[CXC-PC-V05-T-UI-PROCESS] (spec 95 r30, library 0.5.1): a declared `ui` is served by
the plug-in's OWN runner process, on the port the host assigns and the runner hands to the
plug-in as `self.ui_port` before start.

Rows P1 to P9, each on a fresh state root. The fixture plug-in `ui_probe` is a copy of
hello-world v1 whose start callback records `ui_port` FIRST (value, type, that the attribute
exists), then binds 127.0.0.1 at exactly `ui_port` and serves /healthz. The sockets are read
from the process table (`lsof`, `psutil`), never from the library's own report.

Two planted FIXTURE faults are driven through the environment variable UI_PROBE_MODE
(`helper`: the listener is held by a detached helper process; `any`: the plug-in binds
0.0.0.0); the seven library faults are run by editing a COPY of the library (see the build
report). Every test must be able to fail: each of the nine faults is caught.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import signal
import socket
import subprocess
import time
from pathlib import Path

import psutil
import pytest

from v03_helpers import D, do_install, do_upgrade
from wave2_helpers import MADE, TestHost, fixture_copy, wait_for

import compose_plugins as _pkg

#: the library under test: derived from the imported package, never a fixed path
LIB = Path(_pkg.__file__).resolve().parent

UI = {"port_arg": "--port {port}", "ui_path": "/", "health_path": "/healthz"}
SIB = "sibling_one"

# --------------------------------------------------------------------------- #
# The fixture plug-in: hello-world v1 plus a start that records `ui_port`, then binds.
# --------------------------------------------------------------------------- #
PROBE_HELPERS = '''

import json as _json, os as _os, subprocess as _sp, sys as _sys, threading as _th, time as _time
import socketserver as _ss
from http.server import BaseHTTPRequestHandler as _H, ThreadingHTTPServer as _TS


class _S(_TS):
    """No name lookup: HTTPServer.server_bind asks socket.getfqdn(host) for a name that no
    test reads, and a resolver that is slow makes the bind outlast the host's start wait."""

    def server_bind(self):
        _ss.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


_HELPER = (
    "import sys, time, socketserver\\n"
    "from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer\\n"
    "class S(ThreadingHTTPServer):\\n"
    "    def server_bind(self):\\n"
    "        socketserver.TCPServer.server_bind(self)\\n"
    "        self.server_name, self.server_port = self.server_address[:2]\\n"
    "class H(BaseHTTPRequestHandler):\\n"
    "    def do_GET(self):\\n"
    "        self.send_response(200); self.send_header('Content-Length', '2'); self.end_headers()\\n"
    "        self.wfile.write(b'ok')\\n"
    "    def log_message(self, *a): pass\\n"
    "s = S(('127.0.0.1', int(sys.argv[1])), H)\\n"
    "import threading; threading.Thread(target=s.serve_forever, daemon=True).start()\\n"
    "time.sleep(90)\\n")


class _Handler(_H):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass

_IMPORT_ARGV = list(_sys.argv)


def _record(inst):
    path = _os.environ.get("UI_PROBE_RECORD")
    if not path:
        return
    val = getattr(inst, "ui_port", None)
    with open(path, "a") as f:
        f.write(_json.dumps({"has": hasattr(inst, "ui_port"), "value": val,
                             "type": type(val).__name__, "pid": _os.getpid(),
                             "in_start": True, "argv": list(_sys.argv), "import_argv": _IMPORT_ARGV}) + "\\n")


def _serve(inst):
    mode = _os.environ.get("UI_PROBE_MODE", "bind")
    port = getattr(inst, "ui_port", None)
    if mode == "nobind" or port is None:
        return
    if mode == "helper":
        proc = _sp.Popen([_sys.executable, "-c", _HELPER, str(port)], start_new_session=True,
                         stdin=_sp.DEVNULL, stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)
        with open(_os.environ["UI_PROBE_RECORD"] + ".helper", "a") as f:
            f.write(str(proc.pid) + "\\n")
        _time.sleep(1.0)
        return
    srv = _S(("0.0.0.0" if mode == "any" else "127.0.0.1", port), _Handler)
    srv.daemon_threads = True
    _th.Thread(target=srv.serve_forever, daemon=True).start()
'''


def _make(tmp_path, name, *, domain="hello_world", ui=UI, version="1.0.0", contract="0.5"):
    """`ui_probe` (or, with ui=None, a plug-in without `ui`): hello-world v1 renamed to
    ``domain``, stating ``contract``, its start recording then serving."""
    def edit(d):
        d["contract"] = contract
        d["version"] = version
        if ui is None:
            d.pop("ui", None)
        else:
            d["ui"] = dict(ui)
        text = json.dumps(d).replace("hello_world", domain)
        d.clear()
        d.update(json.loads(text))
    dst = fixture_copy(Path(tmp_path), "v1", edit=edit, name=name)
    if domain != "hello_world":
        (dst / "hello_world").rename(dst / domain)
    plugin = dst / domain / "plugin.py"
    text = plugin.read_text().replace("hello_world", domain)
    old = "    def start(self, bus):\n        self._bus = bus\n"
    assert text.count(old) == 1
    text = text.replace(old, "    def start(self, bus):\n        _record(self)\n"
                             "        _serve(self)\n        self._bus = bus\n")
    text = text.replace('version = "1.0.0"', f'version = "{version}"')
    plugin.write_text(text + PROBE_HELPERS)
    return dst


class UiHost(TestHost):
    """The host stub: it assigns the ports it was given, then ones from a free-port picker
    of its own; it records every port it assigned."""

    __test__ = False

    def __init__(self, root, level, ports=()):
        super().__init__(root, level)
        self._ports = list(ports)
        self.assigned: "list[int]" = []

    def assign_ui_port(self, domain):
        port = self._ports.pop(0) if self._ports else free_port(exclude=self.assigned)
        self.assigned.append(port)
        return port


def free_port(exclude=()) -> int:
    while True:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port not in exclude:
            return port


def _stack(tmp_path, level, ports=()):
    from compose_plugins.lifecycle import PluginManager
    host = UiHost(Path(tmp_path) / f"state-{level}", level, ports)
    pm = PluginManager(host)
    MADE.append(pm)
    return host, pm


@pytest.fixture
def probe_env(tmp_path, monkeypatch):
    """The record file every probe start appends to; helper pids are killed afterwards."""
    rec = tmp_path / "record.jsonl"
    monkeypatch.setenv("UI_PROBE_RECORD", str(rec))
    monkeypatch.setenv("UI_PROBE_MODE", os.environ.get("UI_PROBE_MODE", "bind"))
    yield rec
    helpers = Path(str(rec) + ".helper")
    if helpers.exists():
        for line in helpers.read_text().split():
            try:
                os.kill(int(line), signal.SIGKILL)
            except OSError:
                pass


def records(rec) -> "list[dict]":
    rec = Path(rec)
    return [json.loads(x) for x in rec.read_text().splitlines()] if rec.exists() else []


def lsof_pids(port: int, *, listen: bool) -> "set[int]":
    """Every process of the machine holding an inet socket whose LOCAL port is ``port`` (the
    test's own process excluded): a walk of the process table, not the library's report. A
    process that merely has a client socket with ``port`` as its far end is not counted."""
    cmd = ["lsof", "-nP", f"-iTCP:{port}", "-FpnT"] + (["-sTCP:LISTEN"] if listen else [])
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout
    pids, pid = set(), None
    for line in out.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            local = line[1:].split("->")[0]
            if local.rsplit(":", 1)[-1] == str(port):
                pids.add(pid)
    return pids - {os.getpid()}


def http_status(port, path="/healthz") -> int:
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        c.request("GET", path)
        return c.getresponse().status
    finally:
        c.close()


def refused(port) -> bool:
    s = socket.socket()
    s.settimeout(3)
    try:
        s.connect(("127.0.0.1", port))
    except ConnectionRefusedError:
        return True
    except OSError:
        return False
    finally:
        s.close()
    return False


def bindable(port) -> bool:
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def listeners(pid: int) -> "list[tuple[str, int]]":
    return [(c.laddr.ip, c.laddr.port)
            for c in psutil.Process(pid).net_connections(kind="inet") if c.status == "LISTEN"]


def other_inet(pid: int, port: int) -> list:
    """Inet sockets of ``pid`` other than the one LISTEN on ``port`` (accepted connections
    included, given a moment to be released)."""
    def now():
        return [c for c in psutil.Process(pid).net_connections(kind="inet")
                if not (c.status == "LISTEN" and c.laddr.port == port)]
    wait_for(lambda: not now(), 3.0)
    return now()


def install_enable(pm, src, domain=D):
    do_install(pm, src)
    return pm.enable(domain, operator="op")


def ping_answered(host, domain) -> bool:
    got = []
    host.bus().subscribe_events(f"plugins/{domain}/pong", lambda ns, et, d: got.append(d))
    host.bus().publish_event(f"plugins/{domain}/ping", "ping", {})
    return wait_for(lambda: bool(got), 5.0)


def tree_bytes(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


# =========================================================================== #
# P1
# =========================================================================== #
def test_CXC_PC_V05_T_UI_PROCESS_P1_ui_port_is_the_assigned_int_recorded_inside_start_and_served_by_the_runner(
        tmp_path, probe_env):
    p = free_port()
    host, pm = _stack(tmp_path / "p1", "subprocess", [p])
    assert install_enable(pm, _make(tmp_path, "src")) == "running"
    runner = pm.running(D)
    recs = records(probe_env)
    assert len(recs) == 1
    r = recs[0]
    problems = []
    if r["has"] is not True:
        problems.append(f"ui_port was not an attribute inside start: {r}")
    if r["value"] != p:
        problems.append(f"recorded ui_port {r['value']!r} != the assigned {p}")
    if r["type"] != "int":
        problems.append(f"recorded ui_port type {r['type']!r}, not int")
    if r["pid"] != runner.pid:
        problems.append(f"start ran in pid {r['pid']}, not the runner {runner.pid}")
    assert not problems, "\n".join(problems)
    assert http_status(p) == 200
    assert lsof_pids(p, listen=True) == {runner.pid}, "the LISTEN on p is not the runner's alone"
    assert listeners(runner.pid) == [("127.0.0.1", p)], "wrong bind address"
    assert other_inet(runner.pid, p) == [], "the runner holds another inet socket"
    assert p not in [port for _, port in listeners(os.getpid())], "the host process listens on p"


# =========================================================================== #
# P2
# =========================================================================== #
def test_CXC_PC_V05_T_UI_PROCESS_P2_a_bind_failure_fails_start_and_the_host_stays_up(
        tmp_path, probe_env):
    p = free_port()
    host, pm = _stack(tmp_path / "p2", "subprocess", [p])
    sib = _make(tmp_path, "sib", domain=SIB, ui=None)
    do_install(pm, sib)
    assert pm.enable(SIB, operator="op") == "running"
    do_install(pm, _make(tmp_path, "src"))
    occupier = socket.socket()
    occupier.bind(("127.0.0.1", p))
    occupier.listen(1)
    try:
        status = pm.enable(D, operator="op")
        assert status.startswith("failed("), status
        assert "ui_port" in status and str(p) in status, f"the reason does not name the port: {status}"
        assert "Address already in use" in status or "Errno" in status, status
        assert ping_answered(host, SIB), "a sibling plug-in stopped answering"
        assert pm.status(SIB) == "running"
        held = set()
        for ch in psutil.Process().children(recursive=True):
            try:
                conns = ch.net_connections(kind="inet")
            except psutil.Error:
                continue                       # that process has just exited
            held |= {(ch.pid, c.laddr.port) for c in conns if c.status == "LISTEN"}
        assert not {x for x in held if x[1] != p}, f"a plug-in opened another LISTEN: {held}"
        assert [r for r in records(probe_env) if r["value"] not in (None, p)] == []
    finally:
        occupier.close()


# =========================================================================== #
# P3
# =========================================================================== #
@pytest.mark.parametrize("tokens", [["--port", "abc"], [], ["--port", "0"], ["--port", "70000"],
                                    ["--prt", "8080"]])
def test_CXC_PC_V05_T_UI_PROCESS_P3_tokens_that_do_not_match_fail_start_naming_ui_port_not_recovered(
        tmp_path, probe_env, monkeypatch, tokens):
    from compose_plugins import runner as R
    p = free_port()
    real = subprocess.Popen

    def popen(argv, *a, **k):
        if "compose_plugins._child" in argv:
            argv = list(argv[:5]) + tokens          # keep `--fd N`, replace what was appended
        return real(argv, *a, **k)
    monkeypatch.setattr(R.subprocess, "Popen", popen)
    host, pm = _stack(tmp_path / "p3", "subprocess", [p])
    do_install(pm, _make(tmp_path, "src"))
    status = pm.enable(D, operator="op")
    assert status.startswith("failed(") and "ui port not recovered" in status, status
    assert records(probe_env) == [], "the plug-in's start ran although no port was recovered"
    # (only this test's own descendants: another process of the machine may reuse the number)
    mine = {c.pid for c in psutil.Process().children(recursive=True)}
    assert lsof_pids(p, listen=False) & mine == set()


# =========================================================================== #
# P4
# =========================================================================== #
def _after_end(p, label, problems, patient=False):
    def clear():
        return refused(p) and bindable(p) and lsof_pids(p, listen=False) == set()
    if patient:
        wait_for(clear, 2.0)
    if not refused(p):
        problems.append(f"{label}: connecting to p was not refused")
    if not bindable(p):
        problems.append(f"{label}: binding 127.0.0.1 at p failed")
    held = lsof_pids(p, listen=False)
    if held:
        problems.append(f"{label}: processes {sorted(held)} still hold a socket on p")


@pytest.mark.parametrize("op", ["stop", "disable", "uninstall", "upgrade", "kill"])
def test_CXC_PC_V05_T_UI_PROCESS_P4_no_listener_remains_after_the_runner_ends(
        tmp_path, probe_env, op):
    p, p2 = free_port(), free_port()
    host, pm = _stack(tmp_path / f"p4-{op}", "subprocess", [p, p2])
    assert install_enable(pm, _make(tmp_path, "src")) == "running"
    runner = pm.running(D)
    assert http_status(p) == 200
    problems = []
    if op == "stop":
        runner.stop()
    elif op == "disable":
        pm.disable(D, operator="op")
    elif op == "uninstall":
        pm.uninstall(D, operator="op")
    elif op == "upgrade":
        do_upgrade(pm, _make(tmp_path, "src2", version="2.0.0"))
    else:
        os.kill(runner.pid, signal.SIGKILL)
        assert wait_for(lambda: pm.status(D).startswith("failed"), 5.0), pm.status(D)
    try:
        _after_end(p, op, problems, patient=(op == "kill"))
        if op == "upgrade":
            assert pm.status(D) == "running"
            assert records(probe_env)[-1]["value"] == p2
            assert http_status(p2) == 200
            assert lsof_pids(p2, listen=True) == {pm.running(D).pid}
            assert pm.running(D).pid != runner.pid
        assert not problems, "\n".join(problems)
    finally:
        try:
            os.kill(runner.pid, signal.SIGKILL)       # a fault must not leave a runner behind
        except OSError:
            pass


# =========================================================================== #
# P5
# =========================================================================== #
def test_CXC_PC_V05_T_UI_PROCESS_P5_a_restart_gets_a_new_assigned_port_and_the_plugin_reads_it_afresh(
        tmp_path, probe_env):
    p, p2 = free_port(), free_port()
    host, pm = _stack(tmp_path / "p5", "subprocess", [p, p2])
    assert install_enable(pm, _make(tmp_path, "src")) == "running"
    pm.disable(D, operator="op")
    assert pm.enable(D, operator="op") == "running"
    recs = records(probe_env)
    assert [r["value"] for r in recs] == [p, p2]
    assert all(r["type"] == "int" for r in recs)
    assert host.assigned == [p, p2] and p != p2
    assert http_status(p2) == 200
    assert lsof_pids(p2, listen=True) == {pm.running(D).pid}
    assert lsof_pids(p, listen=False) == set()


# =========================================================================== #
# P6
# =========================================================================== #
def test_CXC_PC_V05_T_UI_PROCESS_P6_at_the_inprocess_level_ui_port_is_none_and_nothing_is_served(
        tmp_path, probe_env, monkeypatch):
    p = free_port()
    host, pm = _stack(tmp_path / "p6", "inprocess", [p])
    do_install(pm, _make(tmp_path, "src"))
    calls = []
    real_bind, real_listen = socket.socket.bind, socket.socket.listen
    monkeypatch.setattr(socket.socket, "bind",
                        lambda self, *a: (calls.append(("bind", a)), real_bind(self, *a))[1])
    monkeypatch.setattr(socket.socket, "listen",
                        lambda self, *a: (calls.append(("listen", a)), real_listen(self, *a))[1])
    status = pm.enable(D, operator="op")
    monkeypatch.undo()
    recs = records(probe_env)
    problems = []
    if status != "running":
        problems.append(f"the plug-in is not running: {status}")
    if len(recs) != 1 or recs[0]["has"] is not True or recs[0]["value"] is not None:
        problems.append(f"ui_port should exist and be None inside start: {recs}")
    if lsof_pids(p, listen=False) or p in [port for _, port in listeners(os.getpid())]:
        problems.append("something listens on p")
    if calls:
        problems.append(f"the host process bound or listened: {calls}")
    if host.assigned:
        problems.append(f"the host was asked for a port at the in-process level: {host.assigned}")
    if not ping_answered(host, D):
        problems.append("the plug-in does not answer a ping")
    state = getattr(pm, "ui_state", lambda domain: "<no ui_state>")(D)
    if state != "unavailable-inprocess":
        problems.append(f"ui_state is {state!r}")
    assert not problems, "\n".join(problems)


# =========================================================================== #
# P7
# =========================================================================== #
def test_CXC_PC_V05_T_UI_PROCESS_P7_ui_state_has_exactly_four_values(tmp_path, probe_env,
                                                                    monkeypatch):
    from compose_plugins.errors import PluginContractRefusal
    problems = []

    def want(got, expected, label):
        if got != expected:
            problems.append(f"{label}: {got!r}, expected {expected!r}")

    for level in ("inprocess", "subprocess"):                     # no `ui`: "none"
        host, pm = _stack(tmp_path / f"p7-none-{level}", level)
        do_install(pm, _make(tmp_path, f"none-{level}", ui=None))
        want(pm.ui_state(D), "none", f"no ui, {level}, installed")
        pm.enable(D, operator="op")
        want(pm.ui_state(D), "none", f"no ui, {level}, enabled")
        pm.close()      # release the import package: a second in-process host would collide

    p = free_port()
    host, pm = _stack(tmp_path / "p7-run", "subprocess", [p])
    do_install(pm, _make(tmp_path, "run"))
    want(pm.ui_state(D), "not-running", "installed, never enabled")
    pm.enable(D, operator="op")
    want(pm.ui_state(D), "running", "running")
    pm.running(D).stop()
    want(pm.ui_state(D), "not-running", "after stop")
    host, pm = _stack(tmp_path / "p7-dis", "subprocess")
    do_install(pm, _make(tmp_path, "dis"))
    pm.enable(D, operator="op")
    pm.disable(D, operator="op")
    want(pm.ui_state(D), "not-running", "after disable")

    q = free_port()
    host, pm = _stack(tmp_path / "p7-fail", "subprocess", [q])
    do_install(pm, _make(tmp_path, "fail"))
    occupier = socket.socket()
    occupier.bind(("127.0.0.1", q))
    occupier.listen(1)
    try:
        assert pm.enable(D, operator="op").startswith("failed(")
        want(pm.ui_state(D), "not-running", "after the P2 failure")
    finally:
        occupier.close()

    host, pm = _stack(tmp_path / "p7-inp", "inprocess")
    do_install(pm, _make(tmp_path, "inp"))
    want(pm.ui_state(D), "unavailable-inprocess", "ui at in-process, installed")
    pm.enable(D, operator="op")
    want(pm.ui_state(D), "unavailable-inprocess", "ui at in-process, enabled")

    try:                                                           # not installed
        pm.ui_state("not_installed_one")
        problems.append("ui_state of a domain that is not installed was not refused")
    except PluginContractRefusal as exc:
        if "not_installed_one" not in str(exc):
            problems.append(f"the refusal does not name the domain: {exc}")

    # read-only: the state root is byte for byte unchanged, nothing connects, nothing starts
    host, pm = _stack(tmp_path / "p7-ro", "subprocess", [free_port()])
    do_install(pm, _make(tmp_path, "ro"))
    pm.enable(D, operator="op")
    before = tree_bytes(host.state_root)
    spy = []
    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, lambda self, *a, _n=name: spy.append(_n))
    monkeypatch.setattr(subprocess.Popen, "__init__", lambda self, *a, **k: spy.append("proc"))
    for _ in range(3):
        pm.ui_state(D)
    monkeypatch.undo()
    if tree_bytes(host.state_root) != before:
        problems.append("ui_state changed the state root")
    if spy:
        problems.append(f"ui_state connected or created a process: {spy}")
    assert not problems, "\n".join(problems)


# =========================================================================== #
# P8
# =========================================================================== #
def test_CXC_PC_V05_T_UI_PROCESS_P8_a_plugin_that_never_binds_starts_and_the_library_never_connects(
        tmp_path, probe_env, monkeypatch):
    monkeypatch.setenv("UI_PROBE_MODE", "nobind")
    p = free_port()
    host, pm = _stack(tmp_path / "p8", "subprocess", [p])
    do_install(pm, _make(tmp_path, "src"))
    calls = []
    for name in ("connect", "connect_ex"):
        real = getattr(socket.socket, name)
        monkeypatch.setattr(socket.socket, name,
                            lambda self, *a, _n=name, _r=real: (calls.append((_n, a)), _r(self, *a))[1])
    status = pm.enable(D, operator="op")
    state = getattr(pm, "ui_state", lambda domain: "<no ui_state>")(D)
    pm.disable(D, operator="op")
    monkeypatch.undo()
    recs = records(probe_env)
    assert status == "running", status
    assert len(recs) == 1 and recs[0]["value"] == p and recs[0]["type"] == "int", recs
    assert lsof_pids(p, listen=False) == set()
    assert calls == [], f"the library connected: {calls}"
    assert state == "running"          # the library cannot see the missing bind


# =========================================================================== #
# P9
# =========================================================================== #
def test_CXC_PC_V05_T_UI_PROCESS_P9_a_plugin_without_ui_gets_no_ui_port_and_holds_no_inet_socket(
        tmp_path, probe_env):
    host, pm = _stack(tmp_path / "p9", "subprocess")
    do_install(pm, _make(tmp_path, "src", ui=None))
    assert pm.enable(D, operator="op") == "running"
    recs = records(probe_env)
    assert len(recs) == 1 and recs[0]["has"] is False, f"the library set ui_port: {recs}"
    assert host.assigned == [], "a port was assigned to a plug-in with no ui"
    assert psutil.Process(pm.running(D).pid).net_connections(kind="inet") == []
    # the shipped hello-world fixture, unchanged
    host2, pm2 = _stack(tmp_path / "p9b", "subprocess")
    do_install(pm2, fixture_copy(Path(tmp_path), "v1", name="shipped"))
    assert pm2.enable(D, operator="op") == "running"
    assert psutil.Process(pm2.running(D).pid).net_connections(kind="inet") == []
    # (on the 0.5.0 base the two observations above already hold; the row is red there only
    # through ui_state, which is new in 0.5.1 and is "none" for a plug-in without ui)
    assert pm.ui_state(D) == "none" and pm2.ui_state(D) == "none"


# =========================================================================== #
# Parts of the build the rows above reach but do not name
# =========================================================================== #
@pytest.mark.parametrize("template,appended,port", [
    (["--port", "{port}"], ["--port", "8080"], 8080),
    (["--port={port}"], ["--port=443"], 443),
    (["{port}"], ["65535"], 65535),
    (["--a", "{port}", "--b={port}"], ["--a", "9000", "--b=9000"], 9000),
    (["--port", "{port}"], ["--fd", "7", "--port", "81"], 81),
])
def test_recover_ui_port_matches_token_by_token(template, appended, port):
    from compose_plugins.runner import recover_ui_port, ui_argv_tokens
    assert recover_ui_port(template, appended) == port
    assert ui_argv_tokens(template, port) == appended[-len(template):]


@pytest.mark.parametrize("template,appended", [
    (["--port", "{port}"], []),
    (["--port", "{port}"], ["--port"]),
    (["--port", "{port}"], ["--other", "80"]),
    (["--port", "{port}"], ["--port", "8x"]),
    (["--port", "{port}"], ["--port", "0"]),
    (["--port", "{port}"], ["--port", "65536"]),
    (["--a", "{port}", "--b={port}"], ["--a", "9000", "--b=9001"]),
    (["{port}"], ["--fd"]),
    ([], ["80"]),
])
def test_recover_ui_port_refuses_a_mismatch_naming_ui_port_not_recovered(template, appended):
    from compose_plugins.runner import RunnerRefused, recover_ui_port
    with pytest.raises(RunnerRefused, match="ui port not recovered"):
        recover_ui_port(template, appended)


def test_the_default_assigned_port_is_a_free_loopback_int(tmp_path):
    from compose_plugins.host import Host
    host = TestHost(tmp_path / "st")
    port = Host.assign_ui_port(host, D)
    assert type(port) is int and 1 <= port <= 65535 and bindable(port)


@pytest.mark.parametrize("bad", [0, 65536, "8080", None, True, 80.0])
def test_a_host_that_assigns_an_invalid_port_is_refused(tmp_path, probe_env, bad):
    from compose_plugins.errors import PluginContractRefusal
    host, pm = _stack(tmp_path / "bad", "subprocess", [bad])
    do_install(pm, _make(tmp_path, "src"))
    with pytest.raises(PluginContractRefusal, match="REFUSED"):
        pm.enable(D, operator="op")
    assert records(probe_env) == []


def test_the_child_passes_the_appended_tokens_to_nothing_else():
    """The runner reads `port_arg` (runner.py); the child and the conformance script do not."""
    pat = re.compile(r"\bport_arg\b")
    names = sorted(p.name for p in LIB.glob("*.py") if pat.search(p.read_text()))
    assert "_child.py" not in names and "conformance.py" not in names and "runner.py" in names, names


# =========================================================================== #
# Fixes after QA: ui_state makes no host call, the runner's own words cannot collide with
# port_arg, a bad assigned port is refused before enable writes, PluginManager.ui_port
# =========================================================================== #
class SpyHost(UiHost):
    """Counts a call of EVERY public member of Host (``assign_ui_port`` is counted in
    ``assigned`` and left out of ``calls``, which is what a test must see empty)."""

    __test__ = False

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.calls = []
        from compose_plugins.host import Host
        for name in dir(Host):
            if name.startswith("_") or name == "assign_ui_port":
                continue
            member = getattr(self, name)
            if callable(member):
                setattr(self, name, self._wrap(name, member))

    def _wrap(self, name, member):
        def spy(*a, **k):
            self.calls.append(name)
            return member(*a, **k)
        return spy


def _spy_stack(tmp_path, level, ports=()):
    from compose_plugins.lifecycle import PluginManager
    host = SpyHost(Path(tmp_path) / f"state-{level}", level, ports)
    pm = PluginManager(host)
    MADE.append(pm)
    return host, pm


def test_CXC_PC_V05_T_UI_PROCESS_P9c_ui_state_of_a_plugin_not_running_reads_the_stored_level_and_never_calls_the_host(tmp_path, probe_env):
    host, pm = _spy_stack(tmp_path / "f1", "subprocess", [free_port(), free_port()])
    do_install(pm, _make(tmp_path, "src"))
    host.calls.clear()
    got = [pm.ui_state(D)]                                  # installed, never enabled
    pm.enable(D, operator="op")
    host.calls.clear()
    got.append(pm.ui_state(D))                              # running
    pm.running(D).stop()
    got.append(pm.ui_state(D))                              # stopped
    pm.disable(D, operator="op")
    host.calls.clear()
    got.append(pm.ui_state(D))                              # disabled
    assert got == ["not-running", "running", "not-running", "not-running"]
    assert host.calls == [], f"ui_state called the host: {host.calls}"
    assert len(host.assigned) == 1                          # and asked for no port
    h2, pm2 = _spy_stack(tmp_path / "f1b", "inprocess")
    do_install(pm2, _make(tmp_path, "src2"))
    h2.calls.clear()
    assert pm2.ui_state(D) == "unavailable-inprocess"
    assert h2.calls == []


@pytest.mark.parametrize("port_arg", ["--fd {port}", "--fd={port}", "-h {port}", "{port}",
                                      ["-h", "{port}"]])
def test_CXC_PC_V05_T_UI_PROCESS_P3_a_port_arg_cannot_collide_with_the_runners_own_words(
        tmp_path, probe_env, port_arg):
    p = free_port()
    host, pm = _stack(tmp_path / "f2", "subprocess", [p])
    do_install(pm, _make(tmp_path, "src", ui=dict(UI, port_arg=port_arg)))
    assert pm.enable(D, operator="op") == "running"
    recs = records(probe_env)
    assert len(recs) == 1 and recs[0]["value"] == p and recs[0]["type"] == "int", recs
    assert http_status(p) == 200


@pytest.mark.parametrize("bad", [0, 65536, 70000, "8080", None, True, 80.0])
def test_CXC_PC_V05_T_UI_PROCESS_P9a_a_bad_assigned_port_is_refused_before_enable_writes(
        tmp_path, probe_env, bad):
    from compose_plugins.errors import PluginContractRefusal
    host, pm = _stack(tmp_path / "n1", "subprocess", [bad])
    do_install(pm, _make(tmp_path, "src"))
    before = tree_bytes(host.state_root)
    with pytest.raises(PluginContractRefusal, match="assign_ui_port REFUSED") as ei:
        pm.enable(D, operator="op")
    assert repr(bad) in str(ei.value), "the refusal does not name the value"
    assert pm.state(D) == "installed" and pm.status(D) == "stopped"
    assert pm.running(D) is None
    assert pm.record(D)["state"] == "installed"
    assert tree_bytes(host.state_root) == before, "enable wrote state before refusing"
    assert records(probe_env) == []


def test_CXC_PC_V05_T_UI_PROCESS_P9b_ui_port_is_the_running_assigned_port_and_makes_no_host_call(
        tmp_path, probe_env):
    p, p2 = free_port(), free_port()
    host, pm = _spy_stack(tmp_path / "up", "subprocess", [p, p2])
    do_install(pm, _make(tmp_path, "src"))
    assert pm.ui_port(D) is None
    pm.enable(D, operator="op")
    host.calls.clear()
    asked = list(host.assigned)
    port = pm.ui_port(D)
    assert port == p and type(port) is int
    assert host.calls == [] and host.assigned == asked, "ui_port called the host"
    pm.running(D).stop()
    assert pm.ui_port(D) is None
    pm.disable(D, operator="op")
    assert pm.ui_port(D) is None
    pm.enable(D, operator="op")
    assert pm.ui_port(D) == p2
    nui = _spy_stack(tmp_path / "up2", "subprocess")[1]
    do_install(nui, _make(tmp_path, "src2", ui=None))
    nui.enable(D, operator="op")
    assert nui.ui_port(D) is None
    from compose_plugins.errors import PluginContractRefusal
    before = tree_bytes(host.state_root)
    host.calls.clear()
    asked = list(host.assigned)
    with pytest.raises(PluginContractRefusal, match="not_installed_one"):
        pm.ui_port("not_installed_one")
    assert tree_bytes(host.state_root) == before and host.calls == [] and host.assigned == asked
    inp = _spy_stack(tmp_path / "up3", "inprocess")[1]
    do_install(inp, _make(tmp_path, "src3"))
    inp.enable(D, operator="op")
    assert inp.ui_port(D) is None


@pytest.mark.parametrize("bad", [0, 65536, -1, "8080", 8080.0, None, True])
def test_CXC_PC_V05_T_UI_PROCESS_P9a_a_bad_port_is_refused_at_restart_and_upgrade_before_anything_is_recorded(
        tmp_path, probe_env, bad):
    from compose_plugins.errors import PluginContractRefusal
    p = free_port()
    host, pm = _stack(tmp_path / "p9a-r", "subprocess", [p, bad])
    assert install_enable(pm, _make(tmp_path, "src")) == "running"
    pm.disable(D, operator="op")
    before = tree_bytes(host.state_root)
    with pytest.raises(PluginContractRefusal, match="assign_ui_port REFUSED"):
        pm.enable(D, operator="op")                       # the restart
    assert tree_bytes(host.state_root) == before and pm.state(D) == "disabled"
    # an upgrade of a running plug-in: the old runner is untouched and nothing is recorded
    p3, bad_up = free_port(), bad
    host, pm = _stack(tmp_path / "p9a-u", "subprocess", [p3, bad_up])
    assert install_enable(pm, _make(tmp_path, "src-a")) == "running"
    runner = pm.running(D)
    before = tree_bytes(host.state_root)
    with pytest.raises(PluginContractRefusal, match="assign_ui_port REFUSED"):
        do_upgrade(pm, _make(tmp_path, "src-b", version="2.0.0"))
    assert tree_bytes(host.state_root) == before, "the upgrade recorded before validating"
    assert pm.record(D)["version"] == "1.0.0" and pm.running(D) is runner
    assert pm.ui_port(D) == p3 and http_status(p3) == 200


def test_CXC_PC_V05_T_UI_PROCESS_P9a_the_default_assignment_is_an_int_in_range_and_nothing_listens(
        tmp_path, probe_env):
    from compose_plugins.lifecycle import PluginManager
    host = TestHost(tmp_path / "def", "subprocess")        # the default assign_ui_port
    pm = PluginManager(host)
    MADE.append(pm)
    before = {port for _, port in listeners(os.getpid())}
    assert install_enable(pm, _make(tmp_path, "src")) == "running"
    rec = records(probe_env)[0]
    assert type(rec["value"]) is int and 1 <= rec["value"] <= 65535
    assert pm.ui_port(D) == rec["value"] and http_status(rec["value"]) == 200
    assert {port for _, port in listeners(os.getpid())} == before, "the host listens"


def test_CXC_PC_V05_T_UI_PROCESS_P9c_a_plugin_stopped_after_running_in_process_reads_unavailable(
        tmp_path, probe_env):
    host, pm = _spy_stack(tmp_path / "p9c", "inprocess")
    do_install(pm, _make(tmp_path, "src"))
    pm.enable(D, operator="op")
    pm.disable(D, operator="op")
    host.calls.clear()
    assert pm.ui_state(D) == "unavailable-inprocess"
    assert host.calls == []


# =========================================================================== #
# Spec 95 r31: a declined upgrade asks no port, the port is exactly an int, the runner
# hides the port tokens, and the no-host-callback checks wrap every public Host member
# =========================================================================== #
def test_the_spy_wraps_every_public_host_member(tmp_path):
    from compose_plugins.host import Host
    host = SpyHost(tmp_path / "spy", "subprocess")
    public = [n for n in dir(Host) if not n.startswith("_") and callable(getattr(Host, n))
              and n != "assign_ui_port"]
    assert {"isolation_level", "policy", "data_dir", "bus", "publish_status", "extra_panels",
            "consent_gate"} <= set(public)
    host.isolation_level("inprocess")
    host.data_dir("x")
    host.extra_panels()
    assert host.calls == ["isolation_level", "data_dir", "extra_panels"]


def _lines(root: Path, name: str) -> list:
    f = Path(root) / name
    return [json.loads(x) for x in f.read_text().splitlines() if x.strip()] if f.exists() else []


@pytest.mark.parametrize("bad", ["8080", 0, None, True])
def test_CXC_PC_V05_T_UI_PROCESS_P9g_a_declined_upgrade_asks_no_port_and_writes_one_decline(
        tmp_path, probe_env, bad):
    from compose_plugins.errors import OperatorDeclined
    p = free_port()
    host, pm = _stack(tmp_path / "u1", "subprocess", [p, bad])
    assert install_enable(pm, _make(tmp_path, "src-a")) == "running"
    v2 = _make(tmp_path, "src-b", version="2.0.0")
    prompt = pm.prepare_upgrade(v2)
    asked = list(host.assigned)
    before = _lines(host.state_root, "installs.jsonl")
    with pytest.raises(OperatorDeclined, match="DECLINED by the operator; nothing changed"):
        pm.upgrade(v2, consented_sha256=prompt.manifest_sha256, operator="op", accepted=False)
    new = _lines(host.state_root, "installs.jsonl")[len(before):]
    assert [e.get("event") for e in new] == ["decline"], new
    assert host.assigned == asked, "a declined upgrade asked the host for a port"
    assert pm.running(D) is not None and pm.ui_port(D) == p and http_status(p) == 200


def test_CXC_PC_V05_T_UI_PROCESS_P9d_a_plugin_consented_in_process_but_run_as_subprocess_reads_running(
        tmp_path, probe_env):
    # a collider holds the import package in this process, so enable raises the run to subprocess
    p = free_port()
    ch, cpm = _stack(tmp_path / "p9d-c", "inprocess")
    host, pm = _spy_stack(tmp_path / "p9d", "inprocess", [p])
    do_install(pm, _make(tmp_path, "src"))
    assert pm.record(D)["consented_runs_as"] == "inprocess"
    do_install(cpm, _make(tmp_path, "col", ui=None))
    assert cpm.enable(D, operator="op") == "running"
    assert pm.enable(D, operator="op") == "running"
    assert pm.record(D)["runs_as"] == "subprocess"
    host.calls.clear()
    assert pm.ui_state(D) == "running"
    assert pm.ui_port(D) == p and http_status(p) == 200
    assert host.calls == []
    pm.disable(D, operator="op")
    host.calls.clear()
    assert pm.ui_state(D) == "not-running" and pm.ui_port(D) is None
    assert host.calls == []


def test_CXC_PC_V05_T_UI_PROCESS_P9a_an_int_subclass_port_is_refused(tmp_path, probe_env):
    import enum
    from compose_plugins.errors import PluginContractRefusal

    class Port(enum.IntEnum):
        WEB = 8080
    host, pm = _stack(tmp_path / "u3", "subprocess", [Port.WEB])
    do_install(pm, _make(tmp_path, "src"))
    before = tree_bytes(host.state_root)
    with pytest.raises(PluginContractRefusal, match="assign_ui_port REFUSED"):
        pm.enable(D, operator="op")
    assert tree_bytes(host.state_root) == before


@pytest.mark.parametrize("port_arg", ["--port {port}", "--fd {port}"])
def test_CXC_PC_V05_T_UI_PROCESS_P9e_the_plugin_never_sees_the_port_tokens_in_sys_argv(
        tmp_path, probe_env, port_arg):
    p = free_port()
    host, pm = _stack(tmp_path / "p9e", "subprocess", [p])
    assert install_enable(pm, _make(tmp_path, "src", ui=dict(UI, port_arg=port_arg))) == "running"
    r = records(probe_env)[0]
    assert r["value"] == p
    for label in ("argv", "import_argv"):
        argv = r[label]
        assert str(p) not in argv and "--port" not in argv, (label, argv)
        assert argv.count("--fd") == 1, (label, "the runner's own words are untouched", argv)


@pytest.mark.parametrize("words", [["--bogus", "7", "--fd", "3"], ["--port", "8080", "--fd", "3"],
                                   ["-x"], []])
def test_CXC_PC_V05_T_UI_PROCESS_P9f_the_runner_reads_its_own_options_by_name(words):
    cp = subprocess.run([__import__("sys").executable, "-m", "compose_plugins._child"] + words,
                        capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    assert cp.returncode == 2, (cp.returncode, cp.stderr)
    assert "runner option" in cp.stderr and (words[:1] == [] or words[0] in cp.stderr), cp.stderr


def test_CXC_PC_V05_T_UI_PROCESS_P9f_an_unknown_leading_option_fails_the_start_naming_it(
        tmp_path, probe_env, monkeypatch):
    from compose_plugins import runner as R
    p = free_port()
    real = subprocess.Popen

    def popen(argv, *a, **k):
        if "compose_plugins._child" in argv:
            argv = list(argv[:3]) + ["--bogus", "1"] + list(argv[3:])   # before --fd N
        return real(argv, *a, **k)
    monkeypatch.setattr(R.subprocess, "Popen", popen)
    host, pm = _stack(tmp_path / "p9f", "subprocess", [p])
    do_install(pm, _make(tmp_path, "src"))
    status = pm.enable(D, operator="op")
    assert status.startswith("failed(") and "--bogus" in status, status
    assert "ui port not recovered" not in status
    assert records(probe_env) == []
    mine = {c.pid for c in psutil.Process().children(recursive=True)}
    assert lsof_pids(p, listen=False) & mine == set()
    monkeypatch.undo()
    # the options the runner knows, in the order its table lists them: the start succeeds
    host, pm = _stack(tmp_path / "p9f-ok", "subprocess", [free_port()])
    assert install_enable(pm, _make(tmp_path, "src-ok")) == "running"


def _gated_v2(tmp_path, name):
    """v2 with a NEW EULA: a real consent trigger (CXC-PC-V02-EULA-RECONSENT)."""
    v2 = _make(tmp_path, name, version="2.0.0")
    mp = v2 / "manifest.json"
    d = json.loads(mp.read_text())
    d["eula"] = "EULA.txt"
    mp.write_text(json.dumps(d, indent=2) + "\n")
    (v2 / "EULA.txt").write_text("An end-user licence for the test.\n")
    return v2


class _Raises(Exception):
    pass


@pytest.mark.parametrize("bad", ["8080", 0, None, True, "RAISES", "INTENUM", "GOOD"])
def test_CXC_PC_V05_T_UI_PROCESS_P9g_a_gated_decline_asks_no_port_writes_one_refused_and_one_decline(
        tmp_path, probe_env, bad):
    import enum
    from compose_plugins.errors import ConsentDenied, OperatorDeclined
    p = free_port()
    host, pm = _stack(tmp_path / "p9g-g", "subprocess", [p])
    assert install_enable(pm, _make(tmp_path, "src-a")) == "running"
    v2 = _gated_v2(tmp_path, "src-b")
    prompt = pm.prepare_upgrade(v2)
    assert prompt.gate is True and prompt.content.eula is not None, "the fixture is not gated"
    eula = prompt.content.eula.sha256

    def assign(domain):
        host.assigned.append("ASKED")
        if bad == "RAISES":
            raise _Raises("host exploded")
        if bad == "INTENUM":
            return enum.IntEnum("Port", {"WEB": 8080}).WEB
        return free_port() if bad == "GOOD" else bad
    host.assign_ui_port = assign
    asked, gates = len(host.assigned), len(host.gate_calls)
    before = tree_bytes(host.state_root)
    cons_before = len(_lines(host.state_root, "consent.jsonl"))
    with pytest.raises(OperatorDeclined, match="DECLINED by the operator; nothing changed") as ei:
        pm.upgrade(v2, consented_sha256=prompt.manifest_sha256, operator="op", accepted=False,
                   consented_eula_sha256=eula)
    assert isinstance(ei.value, ConsentDenied)
    assert len(host.assigned) == asked, "a gated decline asked the host for a port"
    cons_all = _lines(host.state_root, "consent.jsonl")
    cons_new = cons_all[cons_before:]
    life_new = _lines(host.state_root, "installs.jsonl")
    after = tree_bytes(host.state_root)
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    assert set(changed) <= {"consent.jsonl", "installs.jsonl"}, changed
    assert [e.get("decision") for e in cons_new] == ["refused"], cons_new
    assert [e.get("event") for e in life_new].count("decline") == 1
    assert life_new[-1].get("event") == "decline"
    assert pm.running(D) is not None and pm.ui_port(D) == p and http_status(p) == 200
    assert pm.record(D)["version"] == "1.0.0"
    del host.assign_ui_port
    # the gate IS reached on the accepted path (control: same fixture, a good port)
    host.assigned.clear()
    host._ports = [free_port()]
    gates = len(host.gate_calls)
    do_upgrade(pm, _gated_v2(tmp_path, "src-c"))
    assert len(host.gate_calls) == gates + 1, "the accepted gated upgrade never reached the gate"
    assert len(host.assigned) == 1


@pytest.mark.parametrize("tokens", [["--bogus", "--port", "{p}"], ["--bogus", "x", "--port", "{p}"]])
def test_CXC_PC_V05_T_UI_PROCESS_P9f_a_non_option_word_before_the_port_tokens_fails_the_start_naming_it(
        tmp_path, probe_env, monkeypatch, tokens):
    from compose_plugins import runner as R
    p = free_port()
    real = subprocess.Popen

    def popen(argv, *a, **k):
        if "compose_plugins._child" in argv:
            argv = list(argv[:5]) + [t.replace("{p}", str(p)) for t in tokens]   # --fd N, then these
        return real(argv, *a, **k)
    monkeypatch.setattr(R.subprocess, "Popen", popen)
    host, pm = _stack(tmp_path / "p9f-x3", "subprocess", [p])
    do_install(pm, _make(tmp_path, "src"))
    status = pm.enable(D, operator="op")
    assert status.startswith("failed(") and "--bogus" in status, status
    assert records(probe_env) == []
    mine = {c.pid for c in psutil.Process().children(recursive=True)}
    assert lsof_pids(p, listen=False) & mine == set()


def test_CXC_PC_V05_T_UI_PROCESS_P9g_an_accepted_upgrade_that_parks_asks_one_port_and_records_none(
        tmp_path, probe_env):
    p, q = free_port(), free_port()
    host, pm = _stack(tmp_path / "p9g2", "subprocess", [p, q])
    assert install_enable(pm, _make(tmp_path, "src-a")) == "running"

    def required(d):
        d["config_schema"] = {"properties": {"need": {"title": "Need", "type": "string"}},
                              "required": ["need"], "title": "Config", "type": "object"}
    v2 = _make(tmp_path, "src-b", version="2.0.0")
    mp = v2 / "manifest.json"
    d = json.loads(mp.read_text())
    required(d)
    mp.write_text(json.dumps(d, indent=2) + "\n")
    src = (v2 / D / "plugin.py").read_text()
    (v2 / D / "plugin.py").write_text(src.replace(
        "greeting: str = \"hello\"", "greeting: str = \"hello\"\n        need: str"))
    try:
        do_upgrade(pm, v2)
    except Exception:
        pass
    assert host.assigned == [p, q], host.assigned
    assert lsof_pids(q, listen=False) == set()
    assert str(q).encode() not in b"".join(tree_bytes(host.state_root).values())


def _child_run(words, template=None):
    """Run the runner's own entry directly: words after `-m compose_plugins._child`, with a
    configure frame (and a start frame) on the inherited link."""
    import sys as _s
    a, b = socket.socketpair()
    b.set_inheritable(True)
    proc = subprocess.Popen([_s.executable, "-m", "compose_plugins._child", "--fd", str(b.fileno())]
                            + words, pass_fds=(b.fileno(),), stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    b.close()
    cfg = {"_ctl": "configure", "domain": "hello_world", "entry": "hello_world.plugin:HelloWorld",
           "sys_path": [], "config": {}, "publishes": [], "subscribes": [], "ui_port_arg": template}
    a.sendall((json.dumps(cfg) + "\n" + json.dumps({"_ctl": "start"}) + "\n").encode())
    try:
        err = proc.communicate(timeout=30)[1].decode()
    finally:
        a.close()
    return proc.returncode, err


def test_CXC_PC_V05_T_UI_PROCESS_P9f_a_repeated_runner_option_is_named_as_a_duplicate():
    rc, err = _child_run(["--fd", "999", "--port", "5"], ["--port", "{port}"])
    assert rc == 2 and "duplicate runner option '--fd'" in err, (rc, err)
    assert "unknown runner option" not in err


def test_CXC_PC_V05_T_UI_PROCESS_P9f_the_port_heading_appears_only_when_the_plugin_declares_a_ui():
    rc, err = _child_run(["--bogus", "--port", "5"], ["--port", "{port}"])
    assert rc == 2 and err.startswith("ui port not recovered: unknown runner option '--bogus'"), err
    rc, err = _child_run(["--bogus", "7"], None)              # no ui: nothing to do with ports
    assert rc == 2 and "unknown runner option '--bogus'" in err, (rc, err)
    assert "ui port not recovered" not in err and "port tokens" not in err, err


# =========================================================================== #
# The probe waits for no name lookup
# =========================================================================== #
#: A child that looks a name up fails at once and says so. ``http.server.HTTPServer`` does,
#: in ``server_bind``: ``socket.getfqdn(host)``, a reverse lookup that asks the machine's
#: resolver. Where that is slow (a CI runner's, for 23 minutes of one run) the bind of the
#: probe takes longer than the host's 15 s wait for the start handshake, and every test that
#: starts a probe fails with "no start handshake", though the library did nothing wrong.
NO_LOOKUP = '''
import socket


def _refused(*args, **kwargs):
    raise RuntimeError("a name lookup was made by the probe: socket.getfqdn/gethostbyaddr%r" % (args,))


socket.getfqdn = socket.gethostbyaddr = _refused
'''


@pytest.mark.parametrize("mode", ["bind", "any", "helper"])
def test_the_probe_serves_its_port_without_a_name_lookup(tmp_path, probe_env, monkeypatch, mode):
    guard = tmp_path / "no-lookup"
    guard.mkdir()
    (guard / "sitecustomize.py").write_text(NO_LOOKUP)
    old = os.environ.get("PYTHONPATH")
    monkeypatch.setenv("PYTHONPATH", str(guard) + (os.pathsep + old if old else ""))
    monkeypatch.setenv("UI_PROBE_MODE", mode)
    p = free_port()
    host, pm = _stack(tmp_path / "nolookup", "subprocess", [p])
    status = install_enable(pm, _make(tmp_path, "src"))
    assert status == "running", status

    def served():
        try:
            return http_status(p) == 200
        except OSError:
            return False
    assert wait_for(served, 5.0), f"nothing serves {p} in mode {mode!r}: the probe's server did not bind"
