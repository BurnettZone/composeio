"""What still waits when a connection ends is dropped with it, not kept until Python's collector comes by."""
from __future__ import annotations

import socket

from composebus.peer.frame import CH_ACK, CH_STATE, MuxConn


def test_a_connection_that_ends_drops_what_waits():
    near, far = socket.socketpair()
    conn = MuxConn(near, lambda conn, frame: None)
    for ch in (CH_STATE, CH_ACK):
        assert conn.send({"ch": ch})        # its threads aren't started, so both wait
    conn.close()
    far.close()
    assert not conn._hi and not conn._lo and not conn.send({"ch": CH_STATE})
