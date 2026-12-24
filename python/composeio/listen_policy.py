"""Where a service listens: this machine, unless its operator names another address.

The one place that decides. A listener asks `listen_host` for the address to bind, and tells
`warn_if_open` the address and the port once they are bound. Nothing here opens a socket.

This file uses the standard library only and runs on Python 3.9, so that a program that is
deployed without the composeio package can carry a copy, word for word. Run
scripts/sync_listen_policy.py after a change here; tests/test_listen_register.py fails while a
copy differs.
"""
from __future__ import annotations

import ipaddress
import logging

LOOPBACK = "127.0.0.1"
_log = logging.getLogger("composeio.listen")


def listen_host(requested: str | None) -> str:
    """The address to bind: what the operator set, or this machine when nothing (None, or only blanks) was set."""
    if requested is not None and not isinstance(requested, str):
        raise TypeError(f"the host to listen on must be a text or None, not {type(requested).__name__}: {requested!r}")
    return (requested or "").strip() or LOOPBACK


def is_loopback(host: str) -> bool:
    """True when `host` can be reached from this machine only (127.0.0.0/8, ::1, localhost)."""
    name = host.strip().strip("[]").lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def warn_if_open(service: str, host: str, port: int, setting: str = "its host setting", token_set: bool = False) -> bool:
    """Say, in one WARNING line, that other machines can reach `service`, and whether it asks them for anything.

    A service on this machine only says so in one INFO line instead, naming `setting`, the one that opens it:
    a container whose published port reaches nothing is otherwise silent."""
    if is_loopback(host):
        _log.info("%s listens on %s:%s (this machine only); set %s to change that", service, host, port, setting)
        return False
    _log.warning("%s listens on %s:%s, so other machines on the network can reach it, and it %s", service, host, port,
                 "asks them only for its token" if token_set else "has no login")
    return True
