"""A stopped PeerHub accepts nothing, and its accept thread ends.

Regression test for a fault seen on Linux only. PeerHub.stop() closed its
listening socket with a bare close() while the accept thread was blocked in
accept() on it. Linux keeps such a socket listening until that accept() returns,
so a connection made after stop() still succeeded and the accept thread received
it and started a session on the stopped hub. macOS refuses the connection.
"""

import socket
import threading
import time

from composebus.peer import PeerHub


def _wait_until(predicate, timeout=5.0, step=0.01):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


def _hub_accept_threads():
    return [t for t in threading.enumerate() if t.name == "hub-accept" and t.is_alive()]


def _connect_after_stop(port):
    """Connect to the stopped hub's port. Returns how the attempt ended: refused,
    end of stream at once, or still open after 1 s (the fault)."""
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=1.0)
    except OSError:
        return "refused"
    try:
        sock.settimeout(1.0)
        try:
            data = sock.recv(1)
        except socket.timeout:
            return "open"
        except OSError:
            return "closed"
        return "closed" if data == b"" else "open"
    finally:
        sock.close()


def test_stopped_hub_refuses_a_connection_and_its_accept_thread_ends():
    before = set(_hub_accept_threads())
    hub = PeerHub(auth_token="TESTTOKEN")
    hub.start()
    port = hub.port
    ours = [t for t in _hub_accept_threads() if t not in before]
    assert len(ours) == 1, "start() runs one accept thread"
    accept_thread = ours[0]
    time.sleep(0.1)  # let the accept thread block in accept()

    hub.stop()

    outcome = _connect_after_stop(port)
    assert outcome in ("refused", "closed"), (
        f"a connection to a stopped hub must be refused or closed at once, got {outcome!r}")
    time.sleep(0.2)  # time for a wrongly accepted connection to become a session
    assert hub._sessions == [], "a stopped hub must start no session"
    assert _wait_until(lambda: not accept_thread.is_alive(), timeout=1.0), (
        "the accept thread must end when the hub stops")
