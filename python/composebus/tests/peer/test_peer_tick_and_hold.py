"""The peer cases of two composeio tests, moved with the peer transport
(REQ-PEER-TESTS-MOVE-AND-ADAPT): from test_transport_mqtt_do_not_hold, the peer
link's handling of the do-not-hold mark; from test_tick_threads_survive, the
peer link's reconnect loop and the critical-ack pump surviving one failed tick,
and a link without auto-reconnect ending after one failed session. The bodies
are as they were; the imports name composebus.
"""

from __future__ import annotations

import time
import types

import pytest

from composebus.bus import ComposeIOBus
from composebus.peer.link import PeerLink
from composebus.transport import BusMessage, MessageType

PERIOD = 0.02


def _msg(ns: str, value, *, hold: bool = True,
         mtype: MessageType = MessageType.STATE) -> BusMessage:
    return BusMessage(namespace=ns, value=value, type=mtype, scope="global",
                      hold=hold)


# --------------------------------------------------------------------------- #
# Every transport with a hold queue honours it: the peer link's replay buffer
# --------------------------------------------------------------------------- #
def test_the_peer_link_drops_and_counts_a_do_not_hold_message_while_down():
    link = PeerLink("127.0.0.1", 1, subscriptions=["#"], auto_reconnect=False)
    assert not link.is_connected
    link.send(_msg("ordinary/a", 1))
    link.send(_msg("rig/beat", 2, hold=False))
    assert [f["ns"] for f in link._buffer.drain()] == ["ordinary/a"]
    assert link._buffer.dropped == 1


class Flaky:
    """Counts calls; raises OSError on call number `bad` only."""

    def __init__(self, bad: int = 2):
        self.n = 0
        self.bad = bad

    def hit(self) -> None:
        self.n += 1
        if self.n == self.bad:
            raise OSError(5, "injected: one failed measurement")


def _wait_for(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def _drive_critical_pump(flaky):
    from composebus.peer.critical import CriticalAckOrigin

    origin = CriticalAckOrigin(ComposeIOBus(), tick_ms=int(PERIOD * 1000))
    origin.pump = flaky.hit
    origin._ensure_thread()
    return origin.close


def _drive_peer_link_session(flaky, monkeypatch, tmp_path):
    """The peer link's reconnect loop: building the session object raises on its 2nd attempt, a
    kind of failure the loop's own OSError handler (the connect) does not cover."""
    from composebus.peer import link as link_mod

    class Conn:
        def __init__(self, *_a, **_k):
            flaky.hit()

        def start(self):
            pass

        def send(self, _fr):
            return True

        def close(self):
            pass

    monkeypatch.setattr(link_mod, "socket", types.SimpleNamespace(
        create_connection=lambda *_a, **_k: object()))
    monkeypatch.setattr(link_mod, "F", types.SimpleNamespace(**{**vars(link_mod.F), "MuxConn": Conn}))
    link = link_mod.PeerLink("127.0.0.1", 1, [], backoff_initial=0.005, backoff_max=0.01,
                             jitter=0.0, connect_timeout=0.01)
    link.start()
    return link.stop


CASES = {
    "peer.critical.CriticalAckOrigin pump loop": _drive_critical_pump,
    "peer.link.PeerLink._run": _drive_peer_link_session,
}


@pytest.mark.parametrize("name", list(CASES))
def test_a_tick_that_raises_once_does_not_end_the_loop(name, monkeypatch, tmp_path, capsys):
    fn = CASES[name]
    flaky = Flaky(bad=2)
    stopper = fn(flaky, monkeypatch, tmp_path) if fn.__code__.co_argcount == 3 else fn(flaky)
    try:
        # call 1 is the start-up/first tick, call 2 raises; calls 3, 4, 5 prove the loop lived.
        assert _wait_for(lambda: flaky.n >= 5), (
            f"{name}: the loop stopped ticking after the exception (calls so far: {flaky.n})")
    finally:
        stopper()


def test_a_peer_link_without_auto_reconnect_ends_after_a_failed_session(monkeypatch):
    """``auto_reconnect=False`` means ONE session, then the link ends, however the session ended. A
    session that FAILS (an exception the guard swallows) must not turn into a reconnect: that was the
    regression of putting the attempt under the guard."""
    from composebus.peer import link as link_mod

    attempts = []

    class Conn:
        def __init__(self, *_a, **_k):
            attempts.append(1)
            raise RuntimeError("injected: the session object cannot be built")

    monkeypatch.setattr(link_mod, "socket", types.SimpleNamespace(
        create_connection=lambda *_a, **_k: object()))
    monkeypatch.setattr(link_mod, "F", types.SimpleNamespace(**{**vars(link_mod.F), "MuxConn": Conn}))
    link = link_mod.PeerLink("127.0.0.1", 1, [], backoff_initial=0.005, backoff_max=0.01,
                             jitter=0.0, connect_timeout=0.01, auto_reconnect=False)
    link.start()
    try:
        assert _wait_for(lambda: not link._runner.is_alive(), timeout=3.0), (
            f"the link went on after a failed session with auto_reconnect=False ({len(attempts)} attempts)")
        assert len(attempts) == 1
    finally:
        link.stop()
