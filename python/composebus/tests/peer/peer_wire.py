"""A peer written by hand: it says hello to a hub with the keys it is given, and reads the answer."""
from __future__ import annotations

import json
import socket
import struct

import composebus


class RawPeer:
    def __init__(self, port: int, **hello):
        self._sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        body = json.dumps({"ch": "hello", "peer_id": "raw", "version": composebus.__version__, **hello}).encode()
        self._sock.sendall(struct.pack(">I", len(body)) + body)

    def _bytes(self, count: int) -> bytes:
        got = b""
        while len(got) < count:
            piece = self._sock.recv(count - len(got))
            if not piece:
                raise EOFError("the hub closed the connection")
            got += piece
        return got

    def read(self) -> dict:
        """The next frame from the hub."""
        return json.loads(self._bytes(struct.unpack(">I", self._bytes(4))[0]))

    def close(self) -> None:
        self._sock.close()
