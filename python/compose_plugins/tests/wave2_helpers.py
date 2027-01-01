"""A minimal test Host for the wave-2 tests (library level, no ComposeIO)."""
from __future__ import annotations

import time

from composebus.bus import ComposeIOBus

from compose_plugins.host import ConsentDecision, Host
from compose_plugins.lifecycle import PluginManager

PING, PONG = "plugins/hello_world/ping", "plugins/hello_world/pong"

#: The source of ``write_raw(data)``, for a hostile test plug-in to include in its own: past the
#: child's filter, right onto the inherited link. The link is found among the files the child
#: has open, whatever their numbers: ``pass_fds`` keeps the host's number, and after a long
#: test run that is past any fixed bound (a scan of fds 3 to 63 then wrote nothing, and the
#: test waited out its timeout). No link at all is a loud error, not a silent return.
#: The one copy: test_wave2_runner.py and phost_helpers.py both include it, before the class.
WRITE_RAW_SRC = '''

def write_raw(data):
    import os as _os
    import socket as _socket
    for fd in sorted(int(n) for n in _os.listdir("/dev/fd")):
        if fd < 3:
            continue
        try:
            link = _socket.socket(fileno=fd)
        except OSError:
            continue
        try:
            if link.family == _socket.AF_UNIX:
                link.sendall(data)
                return
        finally:
            link.detach()
    raise RuntimeError("write_raw: no AF_UNIX link among the open files")
'''


class TestHost(Host):
    __test__ = False

    def __init__(self, root, level="inprocess", auth=None, panels=()):
        super().__init__("testhost", state_root=root, minimum_isolation=level)
        self._bus = ComposeIOBus(bus_id="test")
        self.auth_hook = auth
        self.gate_calls = []
        self._panels = list(panels)
        self.statuses = []

    def consent_gate(self, request):
        self.gate_calls.append(request)
        op = request.operator or "nobody"
        return ConsentDecision("granted" if request.accepted else "refused", op)

    def validate_section(self, section):
        return []

    def render_section(self, section):
        return []

    def bus(self):
        return self._bus

    def publish_status(self, domain, status):
        self.statuses.append((domain, status))

    def extra_panels(self):
        return self._panels


def manifest_for_testhost(data: dict) -> dict:
    data["hosts"]["testhost"] = {}
    return data


#: every manager a test made; tests/conftest.py releases them after each test,
#: as the end of a host process would (one host per process in production)
MADE: list = []


def make(tmp_path, level="inprocess", **kw):
    host = TestHost(tmp_path / f"state-{level}", level, **kw)
    pm = PluginManager(host)
    MADE.append(pm)
    return host, pm


def install(pm, src):
    p = pm.prepare_install(src)
    pm.install(src, consented_sha256=p.manifest_sha256, operator="op", accepted=True)
    return p


def wait_for(pred, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def told(pm, timeout=10.0):
    """(0.7) Wait until the manager's tellers have told the host every status queued so far: a status
    reaches publish_status from the manager's own thread, after the call that recorded it returned."""
    return wait_for(lambda: all(not t._waiting and not t._telling
                                for t in list(getattr(pm, "_tellers", {}).values())), timeout)


def pongs(bus, count=1, expect=1):
    got = []
    bus.subscribe_events(PONG, lambda ns, et, d: got.append(dict(d)))
    for _ in range(count):
        bus.publish_event(PING, "ping", {})
    wait_for(lambda: len(got) >= expect)
    time.sleep(0.1)
    return got


def fixture_copy(tmp_path, version="v1", edit=None, name=None):
    """A copy of hello-world (declaring hosts.testhost too), optionally edited."""
    import json
    import shutil

    from compose_plugins.fixtures import package_dir
    dst = tmp_path / (name or f"pkg-{version}")
    shutil.copytree(package_dir(version), dst,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    mp = dst / "manifest.json"
    data = manifest_for_testhost(json.loads(mp.read_text()))
    if edit is not None:
        edit(data)
    mp.write_text(json.dumps(data, indent=2) + "\n")
    return dst
