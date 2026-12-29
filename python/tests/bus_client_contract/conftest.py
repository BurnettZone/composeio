"""Fixtures for the acceptance tests of spec 109.  The broker is the repository's existing one."""
from __future__ import annotations

import os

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
