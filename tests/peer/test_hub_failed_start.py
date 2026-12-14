"""A PeerHub that fails to start leaves no port open."""
import socket

import pytest

from composeio.peer import PeerHub
from composeio.peer import hub as hub_module


def test_a_start_that_fails_closes_the_socket_it_made(monkeypatch):
    made = []

    class Seen(socket.socket):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)  # so that Python does not close it by throwing it away
    with socket.create_server(("127.0.0.1", 0)) as taken:
        monkeypatch.setattr(hub_module.socket, "socket", Seen)
        with pytest.raises(OSError):
            PeerHub(port=taken.getsockname()[1]).start()
    assert [s.fileno() for s in made] == [-1]
