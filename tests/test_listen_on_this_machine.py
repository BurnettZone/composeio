"""Every service listens on this machine only, unless its operator names another address.

Each test starts the real listener and asks the operating system (lsof) which address it listens on: the code is not read.
The system picks every port (port 0), so a log line that names the port asked for, and not the port bound, is red here.
The programs of services/ are started side by side, on this machine only, and stopped by pid.

test_listen_register.py finds the listeners that nobody has listed here.
"""
from __future__ import annotations

import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

import pytest

ROOT = Path(__file__).resolve().parent.parent
LOOPBACK_ADDRESSES = {"127.0.0.1", "[::1]"}
START_TIMEOUT_S = 90  # print_services waits 10 s for a bus that is not there before it serves
# On GitHub a missing lsof is a failure: a skip there would be a check that nobody misses.
pytestmark = pytest.mark.skipif(shutil.which("lsof") is None and not os.environ.get("GITHUB_ACTIONS"),
                                reason="lsof reads the listening address")


def _listening(pid: int) -> set[tuple[str, int]]:
    """(address, port) of every TCP socket the process listens on, as the system reports it."""
    out = subprocess.run(["lsof", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-P", "-n", "-Fn"],
                         capture_output=True, text=True, check=False).stdout
    rows = [line[1:].rpartition(":") for line in out.splitlines() if line.startswith("n")]
    return {(address, int(port)) for address, _, port in rows}


# ---------------------------------------------------------------------------------------------
# The programs: each is started with its own host setting
# ---------------------------------------------------------------------------------------------
class Svc(NamedTuple):
    name: str                # the name it writes in its log line
    argv: tuple
    cwd: str
    ports: tuple             # its port settings: one listener for each
    host_env: str
    extra_env: dict = {}
    says_where: bool = True  # it has logging set up, so the INFO line is in its log


NO_SDK = {"PYTHONPATH_FIRST": "{tmp}/no-sdk"}  # a folder with an `mcp` that does not import: the server without the SDK
BUS_STORAGE = Svc("bus_storage", ("services/bus_storage/server.py",), ".", ("COMPOSEIO_PORT",), "COMPOSEIO_HOST",
                  {"COMPOSEIO_DATA_DIR": "{tmp}/data"})
FINGERPRINT = Svc("fingerprint_template_store", ("services/fingerprint_template_store/server.py",), ".",
                  ("FINGERPRINT_TEMPLATE_STORE_PORT",), "FINGERPRINT_TEMPLATE_STORE_HOST",
                  {"FINGERPRINT_TEMPLATE_STORE_DATA_DIR": "{tmp}/data"})
RELAY = Svc("coordination_relay", ("services/coordination_relay/server.py",), ".", ("RELAY_PORT",), "RELAY_HOST")
HUB = Svc("service_hub", ("services/service_hub/hub.py",), ".", ("COMPOSEIO_HUB_PORT",), "COMPOSEIO_HUB_HOST",
          {"COMPOSEIO_HUB_DIR": "{tmp}/hub"})
PRINT = Svc("print_services", ("-m", "print_services"), "services", ("PRINT_SERVICES_PORT",), "PRINT_SERVICES_HOST")
COMPOSER = Svc("composer_mcp", ("-m", "composer_mcp"), "services/composer_mcp", ("MCP_PORT",), "MCP_HOST")
SERVICES = {
    "bus_storage": BUS_STORAGE, "fingerprint_template_store": FINGERPRINT, "coordination_relay": RELAY, "service_hub": HUB,
    "print_services": PRINT, "composer_mcp": COMPOSER, "composer_mcp without the SDK": COMPOSER._replace(extra_env=NO_SDK),
    "dom demo": Svc("dom_demo", ("-m", "composeio.render.dom.server"), ".", ("DOM_DEMO_HTTP_PORT", "DOM_DEMO_WS_PORT"),
                    "DOM_DEMO_HOST", says_where=False),
    "dom demo on a ComposeServer": Svc("", ("-m", "composeio.render.dom.demo_composeserver"), ".",
                                       ("DOM_DEMO_HTTP_PORT", "DOM_DEMO_WS_PORT"), "DOM_DEMO_HOST", says_where=False),
}
HOSTS = {"not set": None, "blank": "  ", "this machine": "127.0.0.1", "every address": "0.0.0.0"}
# The other way to start the services that run without the composeio package, and the oldest Python they run on.
MODULES = {"bus_storage": "services.bus_storage.server", "fingerprint_template_store": "services.fingerprint_template_store.server",
           "coordination_relay": "services.coordination_relay.server", "service_hub": "services.service_hub.hub",
           "print_services": "services.print_services.server"}
PYTHONS = [p for p in (sys.executable, shutil.which("python3", path="/usr/bin")) if p]
STARTS = {f"{name}, python {i}, {way}": (python, SERVICES[name]._replace(cwd=".", argv=argv))
          for i, python in enumerate(PYTHONS) for name, module in MODULES.items()
          for way, argv in {"module": ("-m", module), "script": SERVICES[name].argv}.items()
          if argv[0] != "-m" or way == "module"}  # print_services is a package: its server.py is no script


class Seen(NamedTuple):
    addresses: set
    log: str


def _env(svc: Svc, host: str | None, tmp: Path) -> dict:
    prefixes = ("COMPOSEIO_", "RELAY_", "PRINT_", "MCP_", "FINGERPRINT_", "BUS_", "DOM_", "PYTHONPATH")
    extra = {k: v.format(tmp=tmp) for k, v in svc.extra_env.items()}
    path = [extra.pop("PYTHONPATH_FIRST", ""), *(str(ROOT / p) for p in ("python/composebus", "python/compose_plugins", "python"))]
    env = {k: v for k, v in os.environ.items() if not k.startswith(prefixes)}
    env.update(extra, PYTHONPATH=os.pathsep.join(p for p in path if p), PYTHONUNBUFFERED="1", COMPOSEIO_OVERLAY_ENV="none")
    env.update({port: "0" for port in svc.ports}, **({} if host is None else {svc.host_env: host}))
    return env


def _wait(proc: subprocess.Popen, svc: Svc, log: Path) -> Seen:
    """Wait until the program listens on all its ports and has written what it says about them."""
    deadline = time.time() + START_TIMEOUT_S
    while time.time() < deadline:
        assert proc.poll() is None, f"{svc.argv} ended early (status {proc.returncode}):\n{log.read_text()[-1500:]}"
        addresses, text = _listening(proc.pid), log.read_text()
        said = text.count("no login") + text.count("this machine only")
        if len(addresses) >= len(svc.ports) and (said >= len(svc.ports) or not svc.says_where):
            time.sleep(0.5)  # a second line would be one too many, so give it the time to come
            return Seen(_listening(proc.pid), log.read_text())
        time.sleep(0.3)
    raise AssertionError(f"{svc.argv} did not say where it listens in {START_TIMEOUT_S} s: {addresses}\n{text[-1500:]}")


def observe(svc: Svc, host: str | None, tmp: Path, python: str = sys.executable) -> Seen:
    """Start the program with this host setting (None = not set) on ports that the system picks, look, and stop it."""
    (tmp / "no-sdk").mkdir()
    (tmp / "no-sdk" / "mcp.py").write_text("raise ImportError('this server runs without the SDK')\n")
    log = tmp / "log.txt"
    with log.open("w") as sink:
        proc = subprocess.Popen([python, *svc.argv], env=_env(svc, host, tmp), cwd=ROOT / svc.cwd, stdout=sink, stderr=subprocess.STDOUT)
    try:
        return _wait(proc, svc, log)
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(10)


@pytest.fixture(scope="module")
def seen(tmp_path_factory):
    """Every program with every host setting, started side by side: what each test asks for is one of these."""
    cases = {(name, host): (svc, HOSTS[host]) for name, svc in SERVICES.items() for host in HOSTS}
    cases.update({start: (svc, None, python) for start, (python, svc) in STARTS.items()})
    cases = dict(sorted(cases.items(), key=lambda case: "print_services" not in str(case[0])))  # those wait longest, so they go first
    with ThreadPoolExecutor(max_workers=12) as pool:
        running = {case: pool.submit(observe, what[0], what[1], tmp_path_factory.mktemp("svc"), *what[2:]) for case, what in cases.items()}
        yield lambda case: running[case].result()


def _no_login_lines(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if "no login" in ln]


@pytest.mark.parametrize("host", [h for h in HOSTS if h != "every address"])
@pytest.mark.parametrize("name", SERVICES)
def test_a_program_listens_on_this_machine_only_until_a_host_is_set(seen, name, host):
    svc, (addresses, log) = SERVICES[name], seen((name, host))
    assert len(addresses) == len(svc.ports) and {a for a, _ in addresses} <= LOOPBACK_ADDRESSES, addresses
    assert _no_login_lines(log) == []
    if svc.says_where:
        [info] = [ln for ln in log.splitlines() if "this machine only" in ln]
        assert svc.name in info and svc.host_env in info and all(f":{port} " in info for _, port in addresses), info


@pytest.mark.parametrize("name", SERVICES)
def test_a_program_opened_to_the_network_says_so_once_for_each_port(seen, name):
    svc, (addresses, log) = SERVICES[name], seen((name, "every address"))
    lines = _no_login_lines(log)
    assert {a for a, _ in addresses} == {"*"} and len(addresses) == len(svc.ports), "the operator's choice was not honoured"
    assert len(lines) == len(svc.ports), f"want one WARNING for each port, got {lines}"
    assert all(svc.name in ln and ("WARNING" in ln or not svc.says_where) for ln in lines), lines
    assert all(any(f" 0.0.0.0:{port}," in ln for ln in lines) for _, port in addresses), f"{addresses}: {lines}"


@pytest.mark.parametrize("start", STARTS)
def test_a_service_starts_as_a_script_and_as_a_module_on_each_python(seen, start):
    assert {a for a, _ in seen(start).addresses} == {"127.0.0.1"}


# ---------------------------------------------------------------------------------------------
# The parts that listen inside the caller's process. Each opener starts one and returns how to stop it.
# ---------------------------------------------------------------------------------------------
def _hub_class():
    try:
        from composebus.peer.hub import PeerHub
    except ImportError:  # composeio 0.1.x: the hub was in composeio
        from composeio.peer.hub import PeerHub
    return PeerHub


def _web(**host):
    from composeio.web import WebBusModule
    module = WebBusModule(port=0, **host)
    module.on_ready()
    return module.on_stop


def _ws_connector(**host):
    from composeio.transport_ws import WSConnector
    connector = WSConnector(port=0, **host)
    connector.start()
    return connector.stop


def _endpoint(kind: str):
    def start(**host):
        from composeio.composeserver import ComposeServer
        server = ComposeServer()
        getattr(server, f"attach_{kind}_endpoint")(port=0, **host)
        return server.stop
    return start


def _peer_hub(**host):
    hub = _hub_class()(**host)
    hub.start()
    return hub.stop


def _plugin(ref: str, **config):
    def start(host="NOT SET"):
        from composeio.composeserver import ComposeServer
        from composeio.composeserver_loader import load_tenant_manifest
        server = ComposeServer()
        chosen = {} if host == "NOT SET" else {"http_host": host}
        manifest = {"plugins": [{"plugin": f"composeio.plugins.{ref}", "config": {**config, "http_port": 0, **chosen}}]}
        load_tenant_manifest(server, "haven", manifest)
        return server.stop
    return start


class Part(NamedTuple):
    start: object
    name: str      # in its log line
    setting: str   # in its log line
    module: str    # where its `warn_if_open` stands


STORE = "bus_storage:BusStoragePlugin"
TEMPLATES = "fingerprint_template_store:FingerprintTemplateStorePlugin"


@pytest.fixture
def parts(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPOSEIO_BUS_STORAGE_SERVICE", str(ROOT / "services/bus_storage/server.py"))
    data = str(tmp_path / "data")
    return {
        "WebBusModule": Part(_web, "WebBusModule", "host", "composeio.web"),
        "WebSocket connector": Part(_ws_connector, "ws_endpoint", "host", "composeio.transport_ws"),
        "WebSocket endpoint": Part(_endpoint("ws"), "ws_endpoint", "host", "composeio.transport_ws"),
        "agent endpoint": Part(_endpoint("mcp"), "mcp_endpoint", "host", "composeio.transport_mcp"),
        "PeerHub": Part(_peer_hub, "PeerHub", "host", _hub_class().__module__),
        "bus_storage plug-in": Part(_plugin(STORE, data_dir=data, serve_http=True), "bus_storage", "http_host", "composeio.plugins.bus_storage"),
        "fingerprint plug-in": Part(_plugin(TEMPLATES, data_dir=data), "fingerprint_template_store", "http_host",
                                    "composeio.plugins.fingerprint_template_store"),
    }


PARTS = ["WebBusModule", "WebSocket connector", "WebSocket endpoint", "agent endpoint", "PeerHub", "bus_storage plug-in", "fingerprint plug-in"]
NETWORK_PARTS = [p for p in PARTS if p != "agent endpoint"]  # that one refuses to listen on every address


def _opened(start, **host) -> set[tuple[str, int]]:
    """What the process listens on because of `start`."""
    before = _listening(os.getpid())
    stop = start(**host)
    try:
        return _listening(os.getpid()) - before
    finally:
        stop()


def _lines(caplog, level: int) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "composeio.listen" and r.levelno == level]


@pytest.mark.parametrize("host", [{}, {"host": None}, {"host": ""}, {"host": "  "}, {"host": "127.0.0.1"}], ids=lambda h: repr(h.get("host", "not set")))
@pytest.mark.parametrize("name", PARTS)
def test_a_part_listens_on_this_machine_only_until_a_host_is_set(parts, name, host, caplog):
    if name == "agent endpoint":
        pytest.importorskip("mcp")
        if not (host.get("host", "set") or "").strip():
            pytest.skip("this endpoint refuses a blank host: test_the_agent_endpoint_refuses_every_address")
    caplog.set_level(logging.INFO)
    [(address, port)] = _opened(parts[name].start, **host)
    assert address in LOOPBACK_ADDRESSES
    assert _lines(caplog, logging.WARNING) == []
    [info] = _lines(caplog, logging.INFO)
    assert f"{parts[name].name} listens on 127.0.0.1:{port} " in info and f"set {parts[name].setting} " in info


@pytest.mark.parametrize("name", NETWORK_PARTS)
def test_a_part_opened_to_the_network_says_so_once(parts, name, caplog):
    [(address, port)] = _opened(parts[name].start, host="0.0.0.0")
    assert address == "*", "the operator's choice was not honoured"
    [line] = _lines(caplog, logging.WARNING)
    assert f"{parts[name].name} listens on 0.0.0.0:{port}," in line and "no login" in line


@pytest.mark.parametrize("host", [["127.0.0.1"], ["0.0.0.0", "::"], b"0.0.0.0", 0], ids=repr)
@pytest.mark.parametrize("name", PARTS)
def test_a_host_that_is_no_text_opens_nothing(parts, name, host):
    before = _listening(os.getpid())
    if "plug-in" in name:  # the plug-in's config is refused, so the server runs without it
        if host == b"0.0.0.0":
            pytest.skip("the config library reads these bytes as the text 0.0.0.0, so the plug-in is opened as for that text")
        assert _opened(parts[name].start, host=host) == set()
    else:
        with pytest.raises(TypeError, match="the host to listen on must be a text or None"):
            parts[name].start(host=host)
    assert _listening(os.getpid()) == before


@pytest.mark.parametrize("name", PARTS)
def test_an_error_after_the_port_is_open_closes_it(parts, name, monkeypatch):
    if name == "agent endpoint":
        pytest.importorskip("mcp")

    def broken(*_args, **_kwargs):
        raise RuntimeError("planted")
    monkeypatch.setattr(f"{parts[name].module}.warn_if_open", broken)
    before = _listening(os.getpid())
    stop = None
    try:
        stop = parts[name].start()
    except RuntimeError as exc:
        assert "planted" in str(exc)
    still_open = _listening(os.getpid()) - before
    if stop:
        stop()
    assert still_open == set()


def test_a_page_that_failed_to_start_can_be_stopped(monkeypatch):
    """`on_stop` waits for the server's loop to end, so it must not know a server whose loop never ran."""
    from composeio import web

    def broken(*_args, **_kwargs):
        raise RuntimeError("planted")
    monkeypatch.setattr(web, "warn_if_open", broken)
    module = web.WebBusModule(port=0)
    with pytest.raises(RuntimeError, match="planted"):
        module.on_ready()
    stopping = threading.Thread(target=module.on_stop, daemon=True)
    stopping.start()
    stopping.join(5)
    assert not stopping.is_alive()


def _connector(kind: str, **settings):
    from composeio.composeserver import ComposeServer
    if kind == "agent":
        pytest.importorskip("mcp")
        from composeio.transport_mcp import MCPConnector as Connector
    else:
        from composeio.transport_ws import WSConnector as Connector
    return Connector(registry=ComposeServer(), **settings)


@pytest.mark.parametrize("kind", ["WebSocket", "agent"])
def test_a_start_that_failed_can_be_stopped_and_tried_again(kind):
    with socket.create_server(("127.0.0.1", 0)) as taken:
        connector = _connector(kind, port=taken.getsockname()[1])
        with pytest.raises(RuntimeError, match="failed to bind"):
            connector.start()
        connector.stop()
    assert _opened(lambda: connector.start() or connector.stop) == {("127.0.0.1", connector.port)}


@pytest.mark.parametrize("kind", ["WebSocket", "agent"])
def test_a_start_that_gave_up_waiting_does_not_open_the_port_later(kind, monkeypatch):
    """A slow name server: the answer comes after `start()` has raised."""
    real, before = socket.getaddrinfo, _listening(os.getpid())

    def slow(host, *args, **kwargs):
        if host == "slow.test":
            time.sleep(0.6)
            host = "127.0.0.1"
        return real(host, *args, **kwargs)
    monkeypatch.setattr(socket, "getaddrinfo", slow)
    connector = _connector(kind, host="slow.test", port=0)
    connector.start_timeout_s = 0.3
    with pytest.raises(RuntimeError, match="failed to bind"):
        connector.start()
    time.sleep(1)
    assert _listening(os.getpid()) == before


def test_a_peer_hub_with_a_token_warns_and_does_not_say_that_it_has_no_login(caplog):
    with_token = _hub_class()(auth_token="planted", host="0.0.0.0")
    with_token.start()
    with_token.stop()
    [line] = _lines(caplog, logging.WARNING)
    assert "PeerHub listens on 0.0.0.0:" in line and "token" in line and "no login" not in line
    assert "planted" not in line, "a token is never written to the log"


# ---------------------------------------------------------------------------------------------
# The agent endpoint refuses to listen on every address, however that is written
# ---------------------------------------------------------------------------------------------
EVERY_ADDRESS = ["", "  ", None, "*", "0.0.0.0", " 0.0.0.0 ", "0", "0.0", "0x0", "000.0.0.0", "::", "[::]", "::0", "0:0:0:0:0:0:0:0",
                 "::ffff:0.0.0.0", "::%1"]


@pytest.mark.parametrize("host", EVERY_ADDRESS, ids=repr)
def test_the_agent_endpoint_refuses_every_address(host):
    from composeio.transport_mcp import MCPConnector, UnsafeBindError
    with pytest.raises(UnsafeBindError):
        MCPConnector(host=host)


def test_the_agent_endpoint_refuses_a_name_that_means_every_address(monkeypatch):
    """A name is looked up when the endpoint starts, so it is judged then, before a port is open."""
    pytest.importorskip("mcp")
    from composeio.composeserver import ComposeServer
    real = socket.getaddrinfo

    def lookup(host, *args, flags=0, **kwargs):
        by_name = host == "everything.test" and not flags & socket.AI_NUMERICHOST
        return real("0.0.0.0" if by_name else host, *args, flags=flags, **kwargs)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    server, before = ComposeServer(), _listening(os.getpid())
    with pytest.raises(RuntimeError, match="refus"):
        server.attach_mcp_endpoint(host="everything.test", port=0)
    assert _listening(os.getpid()) == before


def _own_network_address() -> str | None:
    """An address of this machine that is not loopback (nothing is sent), or None."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))
        except OSError:
            return None
        ip = s.getsockname()[0]
    return None if ip.startswith("127.") else ip


def test_the_agent_endpoint_on_a_network_address_says_so_once(parts, caplog):
    pytest.importorskip("mcp")
    ip = _own_network_address()
    if ip is None:
        pytest.skip("this machine has no network address besides loopback")
    assert {a for a, _ in _opened(parts["agent endpoint"].start, host=ip)} == {ip}
    [line] = _lines(caplog, logging.WARNING)
    assert f"mcp_endpoint listens on {ip}:" in line and "no login" in line


def test_this_run_uses_the_composebus_of_this_checkout():
    """An installed composebus of another version would make every line above a statement about other code."""
    import composebus
    print("composebus.__file__ =", composebus.__file__)
    assert Path(composebus.__file__).with_name("transport.py").read_text() == (ROOT / "python/composebus/composebus/transport.py").read_text()
