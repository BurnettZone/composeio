"""Fixtures for the acceptance tests of spec 109.  The broker is the repository's existing one.

The run writes the generated conformance table (CFG-BCC-CONFORMANCE-TABLE): every result of a
`test_scen_bcc_*` test is kept, and at the end of the session the rows of the Python implementation
are derived and merged into `conformance.generated.tsv` beside these tests (or the path in
COMPOSEIO_BCC_TABLE), with the digest of the run beside it. A test with no result is `not-run`.

A requirement's result is that of its scenario test `test_scen_bcc_<name>` together with every
`test_scen_bcc_<name>__<what>` beside it: it passes only when all of them passed. A test marked
`xfail(strict=True)` that failed as expected is a FAIL of its requirement: it ran, and the build
does not meet it (the row reads `not-yet`); were it to pass, strict makes the run fail. A
`--collect-only` run runs nothing and writes nothing. Every hand edit the merge finds is reported
at the end of the run.
"""
from __future__ import annotations

import datetime
import os
import subprocess
from pathlib import Path

import pytest

# No host overlay in tests, before anything here imports composeio ([CXC-SCL-SCRUB-OVERLAY-PARITY]).
os.environ["COMPOSEIO_OVERLAY_ENV"] = "none"

from tests.test_command_namespace_real_broker import broker  # noqa: F401  (the existing fixture)

from . import surface
from ._rig import FakeClock, FakeTransport


class Rig:
    """Clients on the in-memory transport and the fake clock; all are stopped at the end."""

    def __init__(self, make_transport=FakeTransport):
        self.make_transport = make_transport
        self.clients = []

    def client(self, client_id="app-1", *, clock=None, transport=None, **options):
        clock = clock or FakeClock()
        transport = transport or self.make_transport(clock)
        c = surface.make_client(client_id, transport=transport, clock=clock, **options)
        self.clients.append(c)
        return c, transport, clock

    def started(self, *args, **kwargs):
        c, t, k = self.client(*args, **kwargs)
        c.start()
        k.advance(0)
        return c, t, k

    def close(self):
        for c in self.clients:
            c.stop()


@pytest.fixture
def rig():
    r = Rig()
    yield r
    r.close()


@pytest.fixture
def wire(request):
    """Real clients over MQTT: `wire.proxy` records them, `wire.peer()` is a raw MQTT client."""
    b = request.getfixturevalue("broker")
    from ._wire import Proxy, RawPeer

    class Wire:
        def __init__(self):
            self.broker = b
            self.proxy = Proxy(b.port)
            self.clients, self.peers = [], []

        def client(self, client_id="app-1", **options):
            c = surface.make_client(client_id, broker=self.proxy.address, **options)
            self.clients.append(c)
            return c

        def started(self, client_id="app-1", **options):
            from ._rig import wait_until
            c = self.client(client_id, **options)
            c.start()
            clock = options.get("clock")

            def connected():
                if clock is not None:
                    clock.advance(0)        # a client may start its connection from the clock
                return c.link_state() == "ok"

            wait_until(connected, what=f"{client_id} to connect")
            return c

        def peer(self, **kwargs):
            p = RawPeer(b.port, **kwargs)
            self.peers.append(p)
            return p

        def close(self):
            try:
                for c in self.clients:
                    c.stop()
            finally:
                for p in self.peers:
                    p.close()
                self.proxy.close()

    w = Wire()
    yield w
    w.close()


# --- the generated conformance table (REQ-BCC-CONFORMANCE-TABLE-GENERATED) ----------------------
TABLE_ENV = "COMPOSEIO_BCC_TABLE"
DEFAULT_TABLE = Path(__file__).with_name("conformance.generated.tsv")
_RESULTS: dict = {}


def pytest_runtest_logreport(report):
    name = report.nodeid.rsplit("::", 1)[-1].split("[", 1)[0].split("__", 1)[0]
    if not name.startswith("test_scen_bcc_"):
        return
    if report.failed or (report.skipped and hasattr(report, "wasxfail")):
        _RESULTS[name] = "fail"
    elif report.when == "call" and report.passed:
        _RESULTS.setdefault(name, "pass")


def _as_of() -> str:
    here = Path(__file__).resolve().parent
    try:
        head = subprocess.run(["git", "-C", str(here), "rev-parse", "--short=7", "HEAD"],
                              capture_output=True, text=True, timeout=10).stdout.strip()
        changed = subprocess.run(["git", "-C", str(here), "status", "--porcelain",
                                  "--untracked-files=no"],
                                 capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        head, changed = "", ""
    commit = (head or "unknown") + (" with uncommitted changes" if changed else "")
    return f"{datetime.date.today().isoformat()} {commit}"


def pytest_sessionfinish(session, exitstatus):
    if hasattr(session.config, "workerinput"):
        return                                  # a worker of a distributed run: the controller writes
    if session.config.getoption("collectonly", False):
        return                                  # nothing ran: the table is left as it is
    from composeio.bus_contract import conformance
    table = os.environ.get(TABLE_ENV) or DEFAULT_TABLE
    report = conformance.write_run(dict(_RESULTS), table, _as_of())
    if report["edited"]:
        _say(session, f"bus_client_contract: HAND EDIT of the conformance table {table}: "
             + ", ".join(f"{req} ({impl})" for req, impl in report["edited"])
             + " (changed, deleted, or written by no run); this run overwrote them")


def _say(session, line):
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_line(line, red=True)
    else:
        print(line)
