"""Every service listens on this machine only, unless its operator names another address.

[REQ-NET-LISTEN-LOCAL-DEFAULT] and its scenarios. Each test starts the real service with NO host
setting and asks the operating system (lsof) which address it listens on: the code is not read.
A second group opens each service on purpose and looks for the one WARNING line. The last group
finds a service nobody listed (scan of the shipped code) and proves the scan on a planted one.

The services are started on a free high port, on this machine only, and stopped by pid.
"""
from __future__ import annotations

import ast
import logging
import os
import shutil
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

import pytest

ROOT = Path(__file__).resolve().parent.parent
CANONICAL = ROOT / "python" / "composeio" / "listen_policy.py"
LOOPBACK_ADDRESSES = {"127.0.0.1", "[::1]"}
START_TIMEOUT_S = 60  # print_services waits 10 s for a bus that is not there before it serves

pytestmark = pytest.mark.skipif(shutil.which("lsof") is None, reason="lsof reads the listening address")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _listening(pid: int) -> list[tuple[str, int]]:
    """(address, port) of every TCP socket the process listens on, as the system reports it."""
    out = subprocess.run(["lsof", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-P", "-n", "-Fn"],
                         capture_output=True, text=True, check=False).stdout
    rows = [line[1:] for line in out.splitlines() if line.startswith("n")]
    return sorted({(r.rpartition(":")[0], int(r.rpartition(":")[2])) for r in rows})


def _on_port(pid: int, port: int) -> list[str]:
    return [a for a, p in _listening(pid) if p == port]


class Svc(NamedTuple):
    name: str
    argv: tuple
    cwd: str
    port_env: str
    host_env: str
    extra_env: dict


SERVICES = [
    Svc("bus_storage", ("services/bus_storage/server.py",), ".", "COMPOSEIO_PORT", "COMPOSEIO_HOST",
        {"COMPOSEIO_DATA_DIR": "{tmp}/bus_storage"}),
    Svc("fingerprint_template_store", ("services/fingerprint_template_store/server.py",), ".",
        "FINGERPRINT_TEMPLATE_STORE_PORT", "FINGERPRINT_TEMPLATE_STORE_HOST",
        {"FINGERPRINT_TEMPLATE_STORE_DATA_DIR": "{tmp}/fp"}),
    Svc("coordination_relay", ("services/coordination_relay/server.py",), ".", "RELAY_PORT", "RELAY_HOST", {}),
    Svc("service_hub", ("services/service_hub/hub.py",), ".", "COMPOSEIO_HUB_PORT", "COMPOSEIO_HUB_HOST",
        {"COMPOSEIO_HUB_DIR": "{tmp}/hub"}),
    Svc("print_services", ("-m", "print_services"), "services", "PRINT_SERVICES_PORT", "PRINT_SERVICES_HOST", {}),
    Svc("composer_mcp", ("-m", "composer_mcp"), "services/composer_mcp", "MCP_PORT", "MCP_HOST", {}),
]
PREFIXES = ("COMPOSEIO_", "RELAY_", "PRINT_", "MCP_", "FINGERPRINT_", "BUS_")


def _env(svc: Svc, port: int, host: str | None, tmp: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(PREFIXES)}
    env.update({k: v.format(tmp=tmp) for k, v in svc.extra_env.items()})
    env[svc.port_env] = str(port)
    if host is not None:
        env[svc.host_env] = host
    env["PYTHONPATH"] = os.pathsep.join(str(ROOT / p) for p in ("python/composebus", "python/compose_plugins", "python"))
    env["COMPOSEIO_OVERLAY_ENV"] = "none"
    return env


def _wait_listening(proc: subprocess.Popen, port: int, log: Path) -> None:
    deadline = time.time() + START_TIMEOUT_S
    while time.time() < deadline:
        if proc.poll() is not None:
            pytest.fail(f"service ended early (status {proc.returncode}):\n{log.read_text()[-1500:]}")
        if _on_port(proc.pid, port):
            return
        time.sleep(0.3)
    pytest.fail(f"service did not listen on {port} in {START_TIMEOUT_S} s:\n{log.read_text()[-1500:]}")


@contextmanager
def running(svc: Svc, tmp: Path, host: str | None):
    """Start `svc` (host setting `host`, None = not set) on a free port; yield (pid, port, log text reader)."""
    port, log = _free_port(), tmp / f"{svc.name}.log"
    cmd = [sys.executable, *(str(ROOT / a) if a.endswith(".py") else a for a in svc.argv)]
    with log.open("w") as sink:
        proc = subprocess.Popen(cmd, env=_env(svc, port, host, tmp), cwd=ROOT / svc.cwd,
                                stdout=sink, stderr=subprocess.STDOUT)
    try:
        _wait_listening(proc, port, log)
        yield proc.pid, port, log.read_text
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(10)


def _warnings_about_login(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if "WARNING" in ln and "no login" in ln]


# ---------------------------------------------------------------------------------------------
# The two checks on every standalone service
# ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("svc", SERVICES, ids=lambda s: s.name)
def test_a_service_started_with_no_settings_listens_on_this_machine_only(svc, tmp_path):
    """SCEN-NET-LISTEN-NO-SETTINGS: no host setting; the system reports a loopback address."""
    with running(svc, tmp_path, host=None) as (pid, port, read_log):
        addresses, log_text = _on_port(pid, port), read_log()
    assert addresses, "the service listens on no address at all"
    info = [ln for ln in log_text.splitlines() if "this machine only" in ln]
    assert len(info) == 1 and svc.host_env in info[0], f"want one INFO line naming {svc.host_env}: {info}"
    assert set(addresses) <= LOOPBACK_ADDRESSES, f"{svc.name} listens on {addresses}, not on this machine only"


@pytest.mark.parametrize("svc", SERVICES, ids=lambda s: s.name)
def test_opening_a_service_to_the_network_says_so_in_one_warning(svc, tmp_path):
    """SCEN-NET-LISTEN-OPENED: the operator sets 0.0.0.0; one WARNING names service, address, port, no login."""
    with running(svc, tmp_path, host="0.0.0.0") as (pid, port, read_log):
        addresses = _on_port(pid, port)
        lines = _warnings_about_login(read_log())
    assert "*" in addresses or "0.0.0.0" in addresses, "the operator's choice was not honoured"
    assert len(lines) == 1, f"want exactly one 'no login' WARNING line, got {lines}"
    assert svc.name in lines[0] and "0.0.0.0" in lines[0] and str(port) in lines[0], lines[0]


@pytest.mark.parametrize("svc", SERVICES, ids=lambda s: s.name)
def test_a_service_on_this_machine_only_does_not_warn(svc, tmp_path):
    """SCEN-NET-LISTEN-LOCAL-QUIET: the operator names 127.0.0.1; nothing is said about a login."""
    with running(svc, tmp_path, host="127.0.0.1") as (pid, port, read_log):
        assert set(_on_port(pid, port)) <= LOOPBACK_ADDRESSES
        assert _warnings_about_login(read_log()) == []


# ---------------------------------------------------------------------------------------------
# The parts of the package that listen inside the caller's process
# ---------------------------------------------------------------------------------------------
def _warnings(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno == logging.WARNING and "no login" in r.getMessage()]


def _plugin(ref: str, config: dict, tmp: Path):
    from composeio.composeserver import ComposeServer
    from composeio.composeserver_loader import load_tenant_manifest
    srv = ComposeServer()
    result = load_tenant_manifest(srv, "haven", {"plugins": [{"plugin": ref, "config": config}]})
    return srv, next(p for p in result.standup.loaded if p.name == ref.split(":")[0].rsplit(".", 1)[1])


class Plug(NamedTuple):
    ref: str
    config: dict
    name: str
    port_of: object


PLUGINS = [
    Plug("composeio.plugins.fingerprint_template_store:FingerprintTemplateStorePlugin", {"http_enabled": True},
         "fingerprint_template_store", lambda p: p.http_address[1]),
    Plug("composeio.plugins.bus_storage:BusStoragePlugin", {"serve_http": True},
         "bus_storage", lambda p: p._http_server.server_address[1]),
]


def _started_plugin(plug: Plug, tmp: Path, monkeypatch, host: str | None):
    monkeypatch.setenv("COMPOSEIO_BUS_STORAGE_SERVICE", str(ROOT / "services/bus_storage/server.py"))
    config = {**plug.config, "data_dir": str(tmp), "http_port": 0, **({} if host is None else {"http_host": host})}
    return _plugin(plug.ref, config, tmp)


@pytest.mark.parametrize("plug", PLUGINS, ids=lambda p: p.name)
def test_a_plugin_started_with_no_host_listens_on_this_machine_only(plug, tmp_path, monkeypatch, caplog):
    """SCEN-NET-LISTEN-NO-SETTINGS for the two plug-ins that ship in the wheel."""
    caplog.set_level(logging.INFO)
    srv, plugin = _started_plugin(plug, tmp_path, monkeypatch, host=None)
    try:
        addresses = _on_port(os.getpid(), plug.port_of(plugin))
    finally:
        srv.stop()
    info = [r.getMessage() for r in caplog.records if "this machine only" in r.getMessage()]
    assert len(info) == 1 and "http_host" in info[0], info
    assert addresses and set(addresses) <= LOOPBACK_ADDRESSES, f"{plug.name} plug-in listens on {addresses}"


@pytest.mark.parametrize("plug", PLUGINS, ids=lambda p: p.name)
def test_opening_a_plugin_to_the_network_says_so_in_one_warning(plug, tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    srv, plugin = _started_plugin(plug, tmp_path, monkeypatch, host="0.0.0.0")
    try:
        port, records = plug.port_of(plugin), _warnings(caplog)
    finally:
        srv.stop()
    assert len(records) == 1, [r.getMessage() for r in records]
    assert plug.name in records[0].getMessage() and "0.0.0.0" in records[0].getMessage() and str(port) in records[0].getMessage()


def test_the_web_bus_module_listens_on_this_machine_only_and_warns_when_opened(caplog):
    from composeio.web import WebBusModule
    caplog.set_level(logging.INFO)
    quiet = WebBusModule(port=_free_port())
    quiet.on_ready()
    try:
        assert set(_on_port(os.getpid(), quiet.port)) <= LOOPBACK_ADDRESSES
        assert _warnings(caplog) == []
    finally:
        quiet.on_stop()
    opened = WebBusModule(host="0.0.0.0", port=_free_port())
    opened.on_ready()
    try:
        records = _warnings(caplog)
    finally:
        opened.on_stop()
    assert len(records) == 1 and "0.0.0.0" in records[0].getMessage() and str(opened.port) in records[0].getMessage()


def test_the_ws_endpoint_warns_when_it_is_opened_and_not_when_it_is_not(caplog):
    from composeio.transport_ws import WSConnector
    caplog.set_level(logging.INFO)
    local = WSConnector(port=0)
    local.start()
    try:
        assert set(_on_port(os.getpid(), local.bound_port)) <= LOOPBACK_ADDRESSES
        assert _warnings(caplog) == []
    finally:
        local.stop()
    opened = WSConnector(host="0.0.0.0", port=0)
    opened.start()
    try:
        records = _warnings(caplog)
        port = opened.bound_port
    finally:
        opened.stop()
    assert len(records) == 1 and "0.0.0.0" in records[0].getMessage() and str(port) in records[0].getMessage()


def _own_network_address() -> str | None:
    """An address of this machine that is not loopback (nothing is sent), or None."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))
        except OSError:
            return None
        ip = s.getsockname()[0]
    return None if ip.startswith("127.") else ip


def test_the_mcp_endpoint_listens_here_by_default_and_warns_when_given_a_network_address(caplog):
    pytest.importorskip("mcp")
    ip = _own_network_address()
    if ip is None:
        pytest.skip("this machine has no network address besides loopback")
    from composeio.composeserver import ComposeServer
    caplog.set_level(logging.INFO)
    srv = ComposeServer()
    try:
        local = srv.attach_mcp_endpoint(port=0)
        assert set(_on_port(os.getpid(), local._bound_port)) <= LOOPBACK_ADDRESSES
        assert _warnings(caplog) == []
        opened = srv.attach_mcp_endpoint(host=ip, port=0)
        records, port = _warnings(caplog), opened._bound_port
    finally:
        srv.stop()
    assert len(records) == 1 and ip in records[0].getMessage() and str(port) in records[0].getMessage()


# ---------------------------------------------------------------------------------------------
# The one shared decision
# ---------------------------------------------------------------------------------------------
def test_this_run_uses_the_clones_own_composebus():
    import composebus
    print("composebus.__file__ =", composebus.__file__)
    assert Path(composebus.__file__).resolve().is_relative_to(ROOT), composebus.__file__


def test_the_decision_is_made_in_one_place(caplog):
    """REQ-NET-LISTEN-LOCAL-DEFAULT, rule 1 and 2, on the shared function itself."""
    from composeio import listen_policy as lp
    assert lp.listen_host(None) == lp.listen_host("") == lp.listen_host("  ") == "127.0.0.1"
    assert lp.listen_host("192.0.2.10") == "192.0.2.10"
    for quiet in ("127.0.0.1", "127.1.2.3", "::1", "localhost"):
        assert lp.is_loopback(quiet), quiet
    for open_ in ("0.0.0.0", "::", "192.0.2.10", "example.test", "*"):
        assert not lp.is_loopback(open_), open_
    caplog.set_level(logging.INFO)
    assert lp.warn_if_open("demo", "127.0.0.1", 9, "DEMO_HOST") is False
    assert [r.levelno for r in caplog.records] == [logging.INFO] and "DEMO_HOST" in caplog.records[0].getMessage()
    assert lp.warn_if_open("demo", "0.0.0.0", 9) is True
    assert [r.levelno for r in caplog.records] == [logging.INFO, logging.WARNING]


COPY_FILES = [ROOT / "services" / d / "listen_policy.py"
              for d in ("bus_storage", "fingerprint_template_store", "coordination_relay", "print_services")]
HUB = ROOT / "services" / "service_hub" / "hub.py"
BEGIN, END = "# --- listen_policy: begin (verbatim copy; tests/test_listen_on_this_machine.py)\n", "# --- listen_policy: end\n"


def test_every_standalone_copy_is_the_canonical_text():
    """The services are separate programs, so each carries the text; this test makes drift impossible."""
    canonical = CANONICAL.read_text()
    assert [str(p.relative_to(ROOT)) for p in COPY_FILES if not p.is_file() or p.read_text() != canonical] == []
    hub = HUB.read_text()
    assert BEGIN in hub and END in hub, "the hub carries the text between markers"
    assert hub.split(BEGIN, 1)[1].split(END, 1)[0] == canonical


# ---------------------------------------------------------------------------------------------
# A listener that nobody listed
# ---------------------------------------------------------------------------------------------
SCAN_DIRS = ("python/composeio", "python/composebus/composebus", "python/compose_plugins/compose_plugins",
             "services", "apps", "compose_projects", "admin", "simulator", "tools", "scripts")
SERVER_CALLS = {"ThreadingHTTPServer", "HTTPServer", "TCPServer", "ThreadingTCPServer", "UDPServer",
                "ThreadingUDPServer", "TCPSite", "create_server", "start_server", "create_datagram_endpoint"}
SERVER_BASES = ("HTTPServer", "TCPServer", "UDPServer")

# Listeners that do not use the shared decision, each with the reason that makes that safe.
EXEMPT = {
    "python/compose_plugins/compose_plugins/host.py": "binds 127.0.0.1 itself, to find a free port, and releases it",
    "python/composeio/peer/socketcan.py": "a CAN socket, not a network address",
    "services/can_mqtt_bridge/stress.py": "a CAN socket, not a network address",
    "python/composeio/peer/hub.py": "defaults to 127.0.0.1 and asks for a token when one is set (PeerHub lives in composeio in 0.1.x)",
    "python/composeio/render/dom/server.py": "demo, left out of the wheel (setup.py), host defaults to 127.0.0.1",
    "python/composeio/render/dom/demo_composeserver.py": "demo, left out of the wheel (setup.py), host defaults to 127.0.0.1",
}


def _called_name(node: ast.Call) -> str:
    f = node.func
    return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")


def _owner(node: ast.Call) -> str:
    f = node.func
    return ast.unparse(f.value) if isinstance(f, ast.Attribute) else ""


def _server_subclasses(tree: ast.AST) -> set[str]:
    return {c.name for c in ast.walk(tree) if isinstance(c, ast.ClassDef)
            and any(any(b in ast.unparse(base) for b in SERVER_BASES) for base in c.bases)}


def _opens_a_socket(node: ast.Call, subclasses: set[str], websockets: bool) -> bool:
    name, owner = _called_name(node), _owner(node)
    if name in SERVER_CALLS or name in subclasses or name.endswith("ThreadingServer"):
        return True
    if name == "serve" and ("websockets" in owner or websockets) or name in ("run", "Config") and owner == "uvicorn":
        return True
    return name == "listen" and bool(node.args) or name == "bind" and bool(node.args) and isinstance(node.args[0], ast.Tuple)


def listeners_in(source: str) -> list[int]:
    """Line numbers of the calls in `source` that open a listening socket."""
    tree = ast.parse(source)
    subclasses, websockets = _server_subclasses(tree), "websockets" in source
    return sorted(n.lineno for n in ast.walk(tree)
                  if isinstance(n, ast.Call) and _opens_a_socket(n, subclasses, websockets))


def _shipped_files(root: Path) -> list[Path]:
    files = [p for d in SCAN_DIRS if (root / d).is_dir() for p in (root / d).rglob("*.py")]
    return [p for p in files if "tests" not in p.parts and not p.name.startswith(("test_", "conftest"))]


def unlisted_listeners(root: Path) -> list[str]:
    """Files under `root` that open a listening socket and neither use the shared decision nor are exempt."""
    found = []
    for path in _shipped_files(root):
        rel = path.relative_to(root).as_posix()
        text = path.read_text(errors="replace")
        if listeners_in(text) and "listen_policy" not in text and rel not in EXEMPT:
            found.append(rel)
    return sorted(found)


def test_no_listener_in_the_repository_bypasses_the_shared_decision():
    assert unlisted_listeners(ROOT) == []


def test_the_exemptions_are_still_listeners_and_still_explained():
    stale = [rel for rel, why in EXEMPT.items()
             if not why or not (ROOT / rel).is_file() or not listeners_in((ROOT / rel).read_text())]
    assert stale == []


def test_the_scan_finds_a_planted_service_nobody_listed(tmp_path):
    """Positive control: the scan is not a check that can only pass."""
    (tmp_path / "services" / "newest").mkdir(parents=True)
    planted = tmp_path / "services" / "newest" / "server.py"
    planted.write_text("from http.server import ThreadingHTTPServer\n"
                       "class _S(ThreadingHTTPServer):\n    pass\n"
                       "def main():\n    _S(('0.0.0.0', 9), object).serve_forever()\n")
    assert unlisted_listeners(tmp_path) == ["services/newest/server.py"]
    planted.write_text(planted.read_text() + "from listen_policy import listen_host\n")
    assert unlisted_listeners(tmp_path) == []


@pytest.mark.parametrize("source", [
    "import uvicorn\nuvicorn.run(app, host='0.0.0.0')\n",
    "import websockets\nasync def f():\n    await websockets.serve(h, '0.0.0.0', 1)\n",
    "import socket\ns = socket.socket()\ns.bind(('', 1))\ns.listen(5)\n",
    "from aiohttp import web\nsite = web.TCPSite(runner, '0.0.0.0', 1)\n",
    "import asyncio\nasyncio.start_server(h, '0.0.0.0', 1)\n",
    "from http.server import HTTPServer\nHTTPServer(('', 1), H)\n",
    "svc = load()\nsvc._ThreadingServer(('', 1), H)\n",
    "from websockets.asyncio.server import serve\nasync def f():\n    await serve(h, '0.0.0.0', 1)\n",
], ids=["uvicorn", "websockets", "raw-socket", "aiohttp", "asyncio", "stdlib-http", "server-built-elsewhere", "bare-serve"])
def test_the_scan_knows_each_way_a_socket_is_opened(source):
    assert listeners_in(source) != []
