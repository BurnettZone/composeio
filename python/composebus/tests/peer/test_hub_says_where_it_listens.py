"""PeerHub listens on this machine only until a host is set, and says in one line who can reach it."""
from __future__ import annotations

import logging
import socket

import pytest

from composebus.peer import hub as hub_module
from composebus.peer.hub import PeerHub


def _started(caplog, **settings):
    """-> the address the socket is bound to, its port, and the WARNING lines about who can reach it."""
    caplog.set_level(logging.INFO)
    hub = PeerHub(**settings)
    hub.start()
    try:
        address, port = hub._server.getsockname()
    finally:
        hub.stop()
    return address, port, [r.getMessage() for r in caplog.records if r.name == "composeio.listen" and r.levelno == logging.WARNING]


@pytest.mark.parametrize("settings", [{}, {"host": None}, {"host": ""}, {"host": "  "}, {"host": "127.0.0.1"}], ids=repr)
def test_it_listens_on_this_machine_only_until_a_host_is_set(caplog, settings):
    address, port, warnings = _started(caplog, **settings)
    assert address == "127.0.0.1" and warnings == []
    assert f"PeerHub listens on 127.0.0.1:{port} (this machine only)" in caplog.text


@pytest.mark.parametrize("token,says", [("", "it has no login"), ("a-token", "it asks them only for its token")])
def test_an_open_hub_says_so_once_and_says_no_login_only_without_a_token(caplog, token, says):
    address, port, [line] = _started(caplog, host="0.0.0.0", auth_token=token)
    assert address == "0.0.0.0" and f"PeerHub listens on 0.0.0.0:{port}," in line and line.endswith(says)
    assert "a-token" not in caplog.text


@pytest.mark.parametrize("host", [["127.0.0.1"], b"0.0.0.0", 0], ids=repr)
def test_a_host_that_is_no_text_is_refused(host):
    with pytest.raises(TypeError, match="must be a text or None"):
        PeerHub(host=host)


def test_a_start_that_fails_leaves_no_open_port(monkeypatch):
    made = []

    class Seen(socket.socket):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)
    monkeypatch.setattr(hub_module.socket, "socket", Seen)
    with socket.create_server(("127.0.0.1", 0)) as taken:
        made.clear()
        with pytest.raises(OSError):
            PeerHub(port=taken.getsockname()[1]).start()
    assert [s.fileno() for s in made] == [-1]
