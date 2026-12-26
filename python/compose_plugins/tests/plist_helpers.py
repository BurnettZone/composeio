"""Helpers for the plug-in list tests (spec 102, [SPEC:CXC-PLIST]).

Nothing here touches the network beyond 127.0.0.1: lists and artifacts are
served by a :class:`FakeNet` (the injectable transport) or by a local https
server with a test CA made by ``openssl`` in a temporary folder (no key is kept
in the tree). No address here names the live BurnettZone/gnomon-plugins list
(AC-PLIST-EV-LIVE-LIST-GATE).
"""
from __future__ import annotations

import hashlib
import html
import json
import re
import shutil
import socket
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from compose_plugins import plugin_list
from compose_plugins.plugin_list import ListSource, TransportError
from v02_helpers import wheel_of
from wave2_helpers import fixture_copy

REPO = "example-owner/example-plugins"
LIST_HOST = "https://lists.example.invalid"


def source(name: str = "maker") -> ListSource:
    return ListSource(name, f"{LIST_HOST}/{name}/plugins.json")


def artifact(repo: str = REPO, tag: str = "v1", file: str = "hello_world-1.0.0-py3-none-any.whl") -> str:
    return f"https://github.com/{repo}/releases/download/{tag}/{file}"


def entry(sha: str, **over) -> dict:
    """A valid entry object for hello_world 1.0.0 on the test host, with ``over`` applied
    (a value of None removes the field)."""
    d = {"domain": "hello_world", "name": "Hello World", "description": "Greets on the bus.",
         "repository": REPO, "version": "1.0.0", "artifact_url": artifact(), "sha256": sha,
         "contract": "0.1", "hosts": ["testhost"], "requirements": []}
    d.update(over)
    return {k: v for k, v in d.items() if v is not None}


def list_bytes(*entries: dict, **top) -> bytes:
    return json.dumps({"list_version": 1, "plugins": list(entries), **top}).encode()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def hello_wheel(tmp_path: Path, name: str, version: str = "v1", edit=None) -> bytes:
    """The bytes of a hello_world wheel (declaring hosts.testhost), optionally edited."""
    pkg = fixture_copy(tmp_path, version, edit=edit, name=f"pkg-{name}")
    out = tmp_path / f"whl-{name}"
    out.mkdir()
    return wheel_of(pkg, out).read_bytes()


class FakeNet:
    """The injectable transport: ``routes`` maps an address to bytes, or to an
    exception to raise. ``calls`` records every address asked for."""

    def __init__(self, routes: "dict | None" = None):
        self.routes = dict(routes or {})
        self.calls: "list[str]" = []

    def __call__(self, url, *, sink, max_bytes, timeout_s, max_redirects):
        self.calls.append(url)
        got = self.routes.get(url)
        if got is None:
            raise TransportError("http-status", f"404 from {url}")
        if isinstance(got, BaseException):
            raise got
        sink(got)
        return url

    def count(self, url: str) -> int:
        return self.calls.count(url)


def fields_of(page: str, name: str) -> "list[str]":
    """Every value of the hidden field ``name`` on a page, unescaped."""
    return [html.unescape(v) for v in re.findall(rf"name=['\"]{name}['\"] value=['\"]([^'\"]*)", page)]


def articles(page: str) -> "list[str]":
    return re.findall(r"<article .*?</article>", page)


# --------------------------------------------------------------------------- #
# A local https server with a test CA
# --------------------------------------------------------------------------- #
_CA_CNF = """[req]
distinguished_name = dn
prompt = no
[dn]
CN = compose-plugins plist test CA
[v3_ca]
basicConstraints = critical,CA:TRUE
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
"""
_SRV_CNF = """[req]
distinguished_name = dn
prompt = no
[dn]
CN = 127.0.0.1
[v3_srv]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = IP:127.0.0.1
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid,issuer
"""


def make_ca(folder: Path, tool: "str | None" = None,
            name: str = "compose-plugins plist test CA") -> "tuple[Path, Path, Path]":
    """(CA certificate, server certificate, server key) for 127.0.0.1, made by openssl
    (``tool``, else the first on PATH), under a CA whose common name is ``name``."""
    tool = tool or shutil.which("openssl")
    if tool is None:
        raise AssertionError("the plug-in list's https tests need the openssl program, and it is not here")
    (folder / "ca.cnf").write_text(_CA_CNF.replace("CN = compose-plugins plist test CA", f"CN = {name}"))
    (folder / "srv.cnf").write_text(_SRV_CNF)

    def run(*args: str) -> None:
        subprocess.run([tool, *args], cwd=folder, check=True, capture_output=True, timeout=60)
    run("req", "-x509", "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out",
        "ca.pem", "-days", "2", "-config", "ca.cnf", "-extensions", "v3_ca")
    run("req", "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", "srv.key", "-out", "srv.csr",
        "-config", "srv.cnf")
    run("x509", "-req", "-in", "srv.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
        "-out", "srv.pem", "-days", "2", "-extfile", "srv.cnf", "-extensions", "v3_srv")
    return folder / "ca.pem", folder / "srv.pem", folder / "srv.key"


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:       # quiet
        pass

    def do_GET(self) -> None:                  # noqa: N802 - the http.server name
        self.server.requests.append((self.path, list(self.headers.items())))
        plan = self.server.plan.get(self.path, ("status", 404))
        getattr(self, f"_{plan[0]}")(*plan[1:])

    def _status(self, code: int) -> None:
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _body(self, data: bytes, length: "int | None" = None) -> None:
        self.send_response(200)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def _endless(self) -> None:
        self.send_response(200)
        self.send_header("Connection", "close")
        self.end_headers()
        chunk = b"x" * 65536
        try:
            for _ in range(2048):               # 128 MiB at the most, never forever
                self.wfile.write(chunk)
        except OSError:
            pass
        self.close_connection = True

    def _stall(self, seconds: float) -> None:
        self.server.stop.wait(seconds)
        self._body(b"{}", 2)

    def _trickle(self, seconds: float) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "100")
        self.end_headers()
        self.wfile.write(b"x" * 10)
        self.wfile.flush()
        self.server.stop.wait(seconds)

    def _redirect(self, code: int, location: str) -> None:
        self.send_response(code)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()


class TLSServer:
    """A recording https server on 127.0.0.1: ``plan`` maps a path to
    ("body", bytes[, content_length]), ("endless",), ("stall", s),
    ("trickle", s) (10 bytes, then a stall), ("redirect", code, location) or ("status", code)."""

    def __init__(self, cert: Path, key: Path):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.daemon_threads = True
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert), str(key))
        self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        self.httpd.plan, self.httpd.requests = {}, []
        self.httpd.stop = threading.Event()
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def plan(self) -> dict:
        return self.httpd.plan

    @property
    def requests(self) -> list:
        return self.httpd.requests

    def url(self, path: str) -> str:
        return f"https://127.0.0.1:{self.httpd.server_address[1]}{path}"

    def close(self) -> None:
        self.httpd.stop.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def client_context(ca: Path) -> ssl.SSLContext:
    """A verifying client context that trusts only the test CA."""
    return ssl.create_default_context(cafile=str(ca))


def transport_for(ca: Path):
    return plugin_list.https_transport(ssl_context=client_context(ca))


# --------------------------------------------------------------------------- #
# a raw TLS server whose every answer is a function of the socket
# --------------------------------------------------------------------------- #
class RawTLS:
    def __init__(self, cert, key, handler):
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(str(cert), str(key))
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.handler, self.raw, self.accepts, self.stop = handler, [], 0, threading.Event()
        threading.Thread(target=self._loop, daemon=True).start()

    def url(self, path):
        return f"https://127.0.0.1:{self.port}{path}"

    def _loop(self):
        while not self.stop.is_set():
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.accepts += 1
            threading.Thread(target=self._one, args=(c,), daemon=True).start()

    def _one(self, c):
        try:
            s = self.ctx.wrap_socket(c, server_side=True)
            s.settimeout(10)
            data = b""
            while b"\r\n\r\n" not in data:
                got = s.recv(4096)
                if not got:
                    return
                data += got
            self.raw.append(data)
            path = data.split(b" ", 2)[1].decode()
            self.handler(self, s, path)
        except (OSError, ssl.SSLError):
            pass
        finally:
            try:
                c.close()
            except OSError:
                pass

    def close(self):
        self.stop.set()
        self.sock.close()


class PlainListener:
    """A plain TCP listener that only counts connections (a redirect target that must never be dialled)."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port, self.accepts = self.sock.getsockname()[1], 0
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.accepts += 1
            c.close()

    def close(self):
        self.sock.close()


def answer(s, status=200, headers=(), body=b""):
    head = f"HTTP/1.1 {status} X\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers)
    s.sendall(head.encode() + b"Connection: close\r\n\r\n" + body)


def ok(s, body=b"ok"):
    """200, close-delimited (no Content-Length)."""
    answer(s, 200, [], body)
