"""The test certificate authority of the plug-in list's https tests is trusted by a STRICT
default context whichever openssl program made it.

Python 3.13's ``ssl.create_default_context()`` sets ``VERIFY_X509_STRICT``, which refuses a
server certificate without an Authority Key Identifier. OpenSSL 3 adds one by default;
OpenSSL 1.1.1 (the macOS runner image's ``openssl``) and LibreSSL (macOS's /usr/bin/openssl)
do not. A generator that leaves the extension to the program's defaults makes every https test
read ``unreachable`` on such a machine, and the negative controls pass for the wrong reason.
So every certificate the tests make is checked here, with each openssl this machine has, and
with the strict flag set by hand, so that a Python older than 3.13 checks it too.
"""
from __future__ import annotations

import os
import shutil
import socket
import ssl
import subprocess
import threading

import pytest

from plist_helpers import make_ca
from test_qa_plist_transport_limits import qa_pki


def _openssl_programs() -> "list[str]":
    """Every distinct openssl program here: each on PATH, and the system's own."""
    found = []
    for folder in os.environ.get("PATH", "").split(os.pathsep) + ["/usr/bin"]:
        tool = shutil.which("openssl", path=folder) if folder else None
        if tool and os.path.realpath(tool) not in {os.path.realpath(t) for t in found}:
            found.append(tool)
    return found


def _version(tool: str) -> str:
    return subprocess.run([tool, "version"], capture_output=True, text=True, timeout=30).stdout.strip()


PROGRAMS = _openssl_programs()


def _builders():
    def by_make_ca(folder, tool):
        return make_ca(folder, tool)

    def by_qa_pki(folder, tool):
        d = qa_pki(folder, tool)
        return d / "ca.pem", d / "srv.pem", d / "srv.key"
    return [pytest.param(by_make_ca, id="make_ca"), pytest.param(by_qa_pki, id="qa_pki")]


def _handshake(ca, cert, key) -> "str | None":
    """None when a strict client context trusting ``ca`` completes a handshake to 127.0.0.1
    with a server holding ``cert``; else the verification message."""
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(str(cert), str(key))
    client = ssl.create_default_context(cafile=str(ca))
    client.verify_flags |= ssl.VERIFY_X509_STRICT
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]

        def serve():
            conn, _ = listener.accept()
            try:
                with server.wrap_socket(conn, server_side=True):
                    pass
            except (ssl.SSLError, OSError):
                conn.close()
        t = threading.Thread(target=serve, daemon=True)
        t.start()
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=10) as raw:
                with client.wrap_socket(raw, server_hostname="127.0.0.1"):
                    return None
        except ssl.SSLCertVerificationError as exc:
            return exc.verify_message
        finally:
            t.join(10)


@pytest.mark.skipif(not PROGRAMS, reason="no openssl program here")
@pytest.mark.parametrize("build", _builders())
@pytest.mark.parametrize("tool", PROGRAMS)
def test_the_test_ca_is_trusted_strictly_whichever_openssl_made_it(tmp_path, build, tool):
    ca, cert, key = build(tmp_path, tool)
    problem = _handshake(ca, cert, key)
    print(f"{tool} ({_version(tool)}): {problem or 'trusted'}")
    assert problem is None, f"{tool} ({_version(tool)}) made a chain a strict context refuses: {problem}"


def _subject(tool: str, cert) -> str:
    return subprocess.run([tool, "x509", "-noout", "-subject", "-in", str(cert)], capture_output=True,
                          text=True, check=True, timeout=30).stdout.strip()


@pytest.mark.skipif(not PROGRAMS, reason="no openssl program here")
def test_the_unrelated_ca_of_the_negative_control_has_a_name_of_its_own(tmp_path):
    """``other.pem`` stands for a CA the server's chain has nothing to do with, so it must
    not be a namesake of the CA that signed the server certificate."""
    d = qa_pki(tmp_path)
    assert _subject(PROGRAMS[0], d / "ca.pem") != _subject(PROGRAMS[0], d / "other.pem")
