"""What no other test sees: two threads of a child that send at once, an upgrade that asks the
host for the page's address, the writer thread when a plug-in is closed, and the bytes that a
queue counts."""
from __future__ import annotations

import json
import socket
import threading
import time

from compose_plugins import runner as R
from compose_plugins._child import _Link

from ppage_helpers import (  # noqa: F401 - desk is a fixture
    HOME_UI, Addresses, HomeHost, desk,
)
from wave2_helpers import wait_for

SIZE = 400_000
EACH = 12


def test_two_threads_that_send_at_once_give_whole_lines():
    """The child's link is shared by the plug-in's threads; each line must arrive whole."""
    a, b = socket.socketpair()
    a.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)
    link = _Link(a.detach())
    got = {"bad": 0, "n": 0}

    def send(tag: str) -> None:
        for i in range(EACH):
            link.send((json.dumps({"tag": tag, "i": i, "pad": tag * SIZE}) + "\n").encode())

    def read() -> None:
        lines = b.makefile("rb")
        for _ in range(2 * EACH):
            line = lines.readline()
            try:
                one = json.loads(line)
                assert one["pad"] == one["tag"] * SIZE
            except Exception:                 # noqa: BLE001 - a torn line, counted
                got["bad"] += 1
            got["n"] += 1
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    senders = [threading.Thread(target=send, args=(t,), daemon=True) for t in "xy"]
    for t in senders:
        t.start()
    for t in senders:
        t.join(30)
    reader.join(30)
    b.close()
    assert got == {"bad": 0, "n": 2 * EACH}


def test_an_upgrade_asks_the_host_for_ui_home_once(desk):  # noqa: F811
    d = desk(host=HomeHost, home=Addresses())
    d.install(d.source(ui=HOME_UI))
    d.enable()
    asked = len(d.host.asked)
    d.update(d.source(version="1.1.0", ui=HOME_UI))
    assert d.pm.status("page_printer") == "running"
    assert len(d.host.asked) - asked == 1, d.host.asked
    assert d.starts()[-1]["ui_home"] == d.host.given[-1]


def test_close_waits_for_the_writer_thread():
    """A plug-in that doesn't read: the writer stands in a line when the plug-in is closed."""
    host_end, child_end = socket.socketpair()
    plugin = R.SubprocessPlugin(domain="printer", entry="printer.plugin:P", sys_path=[],
                                config={}, bus=None, publishes=set(), subscribes=set(),
                                on_status=lambda status: None)
    writer = R._Writer(host_end, [], 10, 300.0, lambda reason: None)
    plugin._writer = writer                       # its socket stays open: only the join ends it
    writer.start()
    writer.put(None, b"x" * 4_000_000 + b"\n")
    try:
        assert wait_for(lambda: not writer._waits, 10), "the writer didn't take the line"
        time.sleep(0.05)                          # it stands in the line now
        plugin._close()
        assert not writer.is_alive(), "the writer thread outlives _close"
    finally:
        child_end.close()
        host_end.close()


def test_the_bytes_that_were_written_no_longer_count():
    """A queue that never holds more than its bytes isn't full, however much went through."""
    host_end, child_end = socket.socketpair()
    writer = R._Writer(host_end, [], 1000, 300.0, lambda reason: None)
    writer.byte_limit = 3000
    taken = []
    reader = threading.Thread(target=lambda: taken.extend(iter(lambda: child_end.recv(65536), b"")),
                              daemon=True)
    reader.start()
    writer.start()
    try:
        for n in range(10):
            writer.put("plugins/printer/s", b"s" * 999 + b"\n")
            assert wait_for(lambda: not writer._waits, 10)
        assert wait_for(lambda: sum(map(len, taken)) == 10_000, 10)
        assert writer._bytes == 0 and writer.replaced == writer.dropped == 0
    finally:
        writer.close()
        writer.join(5)
        host_end.close()                          # the reader finds the end, and ends
        reader.join(5)
        child_end.close()
