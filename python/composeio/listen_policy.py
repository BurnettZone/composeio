"""Where a service listens: this machine, unless its operator names another address.

The one place that decides ([REQ-NET-LISTEN-LOCAL-DEFAULT]). A service asks `listen_host` for the
address to bind, and tells `warn_if_open` once it knows its port
(and the name of the setting that opens it). Nothing here opens a socket.

This file uses the standard library only, so that a service that is deployed on its own can carry
a verbatim copy (Python 3.10 or newer, for `str | None`). The copies are checked against this
file by tests/test_listen_on_this_machine.py.
"""
import ipaddress
import logging

LOOPBACK = "127.0.0.1"
_log = logging.getLogger("composeio.listen")


def listen_host(requested: str | None) -> str:
    """The address to bind: what the operator set, or this machine when nothing (or only blanks) was set."""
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


def warn_if_open(service: str, host: str, port: int, setting: str = "its host setting") -> bool:
    """Say, in one WARNING line, that `service` can be reached from other machines and has no login.

    A service on this machine only says so in one INFO line instead, naming `setting`, the one that opens it:
    a container whose published port reaches nothing is otherwise silent."""
    if is_loopback(host):
        _log.info("%s listens on %s:%s (this machine only); set %s to change that", service, host, port, setting)
        return False
    _log.warning("%s listens on %s:%s, so other machines on the network can reach it, and it has no login",
                 service, host, port)
    return True
