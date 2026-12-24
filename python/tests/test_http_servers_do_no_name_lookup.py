"""Every HTTP face the platform starts binds AND listens without asking a resolver for a name.

DEFECT (macOS CI, 3 runs, ``test_subprocess_sigterm_clean_exit_and_port_freed``): ``http.server.HTTPServer.server_bind``
runs ``socket.getfqdn(host)`` BETWEEN ``bind()`` and ``listen()``. On a runner whose resolver is slow the port is BOUND BUT
NOT LISTENING for as long as the lookup takes, and macOS answers a connect to such a port with silence, not a refusal:
``<urlopen error timed out>`` (measured in the NEGATIVE control below). The name is never read by any caller.

Spec: [CXC-NL-HTTP-BIND-NAME-LOOKUP] in corpora/platform-specs/85-composeserver-plugin-contract.lts.

Negative controls (an instrument that can only say yes is not one):
  * ``test_the_stdlib_server_is_unreachable_while_its_lookup_stalls`` shows the probe FAILS on the stdlib class;
  * the static guard is shown to catch a stdlib subclass with no override.
"""
from __future__ import annotations

import ast
import importlib
import importlib.util
import socket
import socketserver
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_SERVICES = _REPO / "services"
for _p in (str(_REPO / "python"), str(_SERVICES)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

_STDLIB_BASES = {"HTTPServer", "ThreadingHTTPServer"}
_SHARED_BASES = {"NoLookupHTTPServer", "NoLookupThreadingHTTPServer", "_NoLookup"}


def _load_file(rel: str):
    path = _REPO / rel
    sys.path.insert(0, str(path.parent))
    try:
        spec = importlib.util.spec_from_file_location("nolookup_" + rel.replace("/", "_").replace(".", "_"), path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(str(path.parent))


def _service(rel: str, attr: str):
    return lambda: getattr(_load_file(rel), attr)


def _mod(name: str, attr: str):
    return lambda: getattr(importlib.import_module(name), attr)


#: EVERY production class that serves HTTP. The static guard below fails if a class exists that is not listed here.
SERVER_CLASSES = {
    "services/bus_storage/server.py:_ThreadingServer": _service("services/bus_storage/server.py", "_ThreadingServer"),
    "services/fingerprint_template_store/server.py:_ThreadingServer":
        _service("services/fingerprint_template_store/server.py", "_ThreadingServer"),
    "services/coordination_relay/server.py:_ThreadingServer":
        _service("services/coordination_relay/server.py", "_ThreadingServer"),
    "services/service_hub/hub.py:_ThreadingServer": _service("services/service_hub/hub.py", "_ThreadingServer"),
    "services/print_services/server.py:_ThreadingServer": _mod("print_services.server", "_ThreadingServer"),
    "python/composeio/plugins/fingerprint_template_store.py:_ThreadingHTTPServer":
        _mod("composeio.plugins.fingerprint_template_store", "_ThreadingHTTPServer"),
    "python/composeio/http_nolookup.py:NoLookupHTTPServer": _mod("composeio.http_nolookup", "NoLookupHTTPServer"),
    "python/composeio/http_nolookup.py:NoLookupThreadingHTTPServer":
        _mod("composeio.http_nolookup", "NoLookupThreadingHTTPServer"),
}


def _probe_while_lookup_stalls(cls, monkeypatch) -> str:
    """Construct ``cls`` on port 0 while every name lookup is stalled; while it is stalled, try to connect to the port it
    bound.  Returns 'accepting' | 'timed out' | 'refused' (what the CLIENT sees; the port is learned from the bind itself,
    so there is no free-port race)."""
    gate = threading.Event()
    bound: list[int] = []
    real_bind = socketserver.TCPServer.server_bind

    def spy(self):
        real_bind(self)
        bound.append(self.socket.getsockname()[1])

    def stalled(*_a, **_k):
        gate.wait(10)
        return "stalled.invalid"

    monkeypatch.setattr(socketserver.TCPServer, "server_bind", spy)
    monkeypatch.setattr(socket, "getfqdn", stalled)
    monkeypatch.setattr(socket, "gethostbyaddr", stalled)
    made: list = []
    t = threading.Thread(
        target=lambda: made.append(cls(("127.0.0.1", 0), BaseHTTPRequestHandler)), daemon=True)
    t.start()
    try:
        for _ in range(200):
            if bound:
                break
            threading.Event().wait(0.01)
        assert bound, "the server never bound"
        threading.Event().wait(0.3)   # let it reach (or pass) the lookup
        c = socket.socket()
        c.settimeout(1.0)
        try:
            c.connect(("127.0.0.1", bound[0]))
            return "accepting"
        except socket.timeout:
            return "timed out"
        except ConnectionRefusedError:
            return "refused"
        finally:
            c.close()
    finally:
        gate.set()
        t.join(5)
        for s in made:
            s.server_close()


@pytest.mark.parametrize("name", sorted(SERVER_CLASSES))
def test_the_face_accepts_connections_while_a_name_lookup_stalls(name, monkeypatch):
    cls = SERVER_CLASSES[name]()
    seen = _probe_while_lookup_stalls(cls, monkeypatch)
    assert seen == "accepting", (
        f"{name}: a client connecting while the resolver is slow got {seen!r}: the port is bound but not "
        "listening until server_bind's name lookup returns")


def test_the_stdlib_server_is_unreachable_while_its_lookup_stalls(monkeypatch):
    """NEGATIVE CONTROL: the probe must be able to say no. The stdlib class is the defect; it must read 'timed out'
    (the CI signature), not 'accepting'."""
    class Stdlib(ThreadingHTTPServer):
        pass
    assert _probe_while_lookup_stalls(Stdlib, monkeypatch) == "timed out"


def _production_files():
    for root in (_REPO / "services", _REPO / "python" / "composeio"):
        for p in sorted(root.rglob("*.py")):
            rel = p.relative_to(_REPO).as_posix()
            if "/tests/" in rel or p.name.startswith("test_") or "node-red" in rel:
                continue
            yield rel, p


def _base_name(node) -> str:
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")


def _scan(src: str):
    """-> (subclass findings [(class, overrides_server_bind, shared_base)], direct-instantiation lines)."""
    tree = ast.parse(src)
    subs, direct = [], []
    for n in ast.walk(tree):
        if isinstance(n, ast.ClassDef):
            bases = {_base_name(b) for b in n.bases}
            if bases & (_STDLIB_BASES | _SHARED_BASES):
                has_bind = any(isinstance(f, ast.FunctionDef) and f.name == "server_bind" for f in n.body)
                subs.append((n.name, has_bind, bool(bases & _SHARED_BASES)))
        elif isinstance(n, ast.Call) and _base_name(n.func) in _STDLIB_BASES:
            direct.append(n.lineno)
    return subs, direct


def test_no_production_code_can_start_a_stdlib_http_server_with_the_lookup():
    """Static guard (the invariant for FUTURE servers): every HTTPServer/ThreadingHTTPServer subclass overrides
    server_bind or derives from the shared no-lookup classes, none is instantiated directly, and each is in
    SERVER_CLASSES (so the behavioural probe runs on it)."""
    problems, found = [], set()
    for rel, p in _production_files():
        subs, direct = _scan(p.read_text())
        for cname, has_bind, shared in subs:
            found.add(f"{rel}:{cname}")
            if not (has_bind or shared):
                problems.append(f"{rel}: class {cname} keeps the stdlib server_bind (name lookup)")
        for ln in direct:
            problems.append(f"{rel}:{ln}: stdlib HTTP server instantiated directly (name lookup)")
    unlisted = sorted(found - set(SERVER_CLASSES))
    assert not problems, "\n".join(problems)
    assert not unlisted, f"server classes missing from SERVER_CLASSES (add them): {unlisted}"


def test_the_static_guard_can_fail():
    """NEGATIVE CONTROL for the guard."""
    subs, direct = _scan(
        "from http.server import ThreadingHTTPServer\n"
        "class S(ThreadingHTTPServer):\n    allow_reuse_address = True\n"
        "def f():\n    return ThreadingHTTPServer(('', 0), None)\n")
    assert subs == [("S", False, False)] and direct == [5]
