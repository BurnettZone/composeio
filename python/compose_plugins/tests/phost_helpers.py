"""Shared helpers for the host side of notices (PHOST-NOTICES, contract 0.6).

What the tests feed to the code is made here, by hand: the notice frames, the raw lines of a
hostile child, the manifests and the plug-in itself. A plug-in runs in a real child process,
which :class:`Bench` or :class:`Desk` ends by its own number, also when the test fails.

The new arguments (``queue_limit`` and so on) are passed only where a test gives them, so
that each test fails on its own against a library without them.
"""
from __future__ import annotations

import fcntl
import json
import os
import signal
import socket
import struct
import termios
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import psutil
import pytest
from composebus.bus import ComposeIOBus
from composebus.bus_clock import shared_clock

from compose_plugins import runner as R
from compose_plugins.host import ConsentDecision
from compose_plugins.lifecycle import PluginManager

from wave2_helpers import TestHost, wait_for

#: a limit where the spec sets none: generous, because the machine may be busy
LONG = 60.0
BIG = 1_000_000
LOGGER = "compose_plugins.runner"

# --------------------------------------------------------------------------- #
# The plug-in. "@" is its domain.
# --------------------------------------------------------------------------- #
PLUGIN = '''\
"""A plug-in for the tests: it writes down what arrives, and does what "do" asks."""
import json
import socket
from typing import ClassVar

from pydantic import BaseModel

from composebus.plugin import ComposePlugin

DO, JOB, DONE, PONG = "plugins/@/do", "plugins/@/job", "plugins/@/done", "plugins/@/pong"


def short(value):
    """The value; a long text in it as its length."""
    if isinstance(value, dict) and "blob" in value:
        return {"blob": len(value["blob"])}
    return value


def write_raw(data):
    """As a hostile child does: past the filter of the child, right onto the link."""
    for fd in range(3, 1024):
        try:
            link = socket.socket(fileno=fd)
        except OSError:
            continue
        try:
            if link.family == socket.AF_UNIX:
                link.sendall(data)
                return
        finally:
            link.detach()


class P(ComposePlugin):
    class Config(BaseModel):
        out: str = ""

    name = "@"
    publishes = [DONE, PONG]
    subscribes = [DO, JOB]
    bus_types: ClassVar[dict] = {DONE: "EVENT", PONG: "EVENT", DO: "EVENT", JOB: "EVENT"}

    def start(self, bus):
        self._bus = bus
        self._out = open(self.config.out, "a") if self.config.out else None
        bus.on_message(self._on)

    def _write(self, *line):
        if self._out is not None:
            self._out.write(json.dumps(line) + "\\n")
            self._out.flush()

    def _on(self, msg):
        if msg.source != "_host":
            return
        state = msg.type.name == "STATE"
        self._write(msg.namespace, msg.type.name, short(msg.value if state else msg.data))
        if msg.namespace == DO:
            self._do(msg.data)
        elif msg.namespace == "plugins/shared/ping":
            self._bus.publish_event(PONG, "pong", msg.data)

    def _do(self, order):
        if "raw" in order:
            with open(order["raw"], "rb") as fh:
                write_raw(fh.read())
        for name, typ, value in order.get("say", ()):
            if typ == "STATE":
                self._bus.publish_state(name, value)
            else:
                self._bus.publish_event(name, "said", value)
        self._bus.publish_event(DONE, "done", {"tag": order["tag"]})

    def stop(self):
        self._write("stop")
'''


def manifest(domain="printer", version="1.0.0", notices=None, contract="0.6") -> dict:
    """The built manifest of :data:`PLUGIN`; without the key ``notices`` when it is None."""
    def entries(*names):
        return [{"namespace": f"plugins/{domain}/{n}", "type": "EVENT"} for n in names]
    out = {
        "contract": contract, "domain": domain, "name": domain.capitalize(), "version": version,
        "description": "A plug-in for the tests of notices.",
        "documentation": f"https://example.invalid/{domain}", "requirements": [],
        "run": {"form": "python", "entry": f"{domain}.plugin:P"},
        "isolation_floor": "inprocess", "hosts": {"testhost": {}},
        "config_schema": {"properties": {"out": {"default": "", "title": "Out",
                                                 "type": "string"}},
                          "title": "Config", "type": "object"},
        "bus": {"publishes": entries("done", "pong"), "subscribes": entries("do", "job")}}
    if notices is not None:
        out["notices"] = notices
    return out


def package(root: Path, data: dict) -> Path:
    """A new package directory that holds ``data`` as its manifest, and the plug-in."""
    domain = data["domain"]
    top = Path(root) / f"src-{len(list(Path(root).glob('src-*')))}-{domain}"
    (top / domain).mkdir(parents=True)
    (top / domain / "__init__.py").write_text("")
    (top / domain / "plugin.py").write_text(PLUGIN.replace("@", domain))
    (top / "manifest.json").write_text(json.dumps(data, indent=2) + "\n")
    return top


# --------------------------------------------------------------------------- #
# Frames, built from PEER-FRAME and from the link's form: one JSON object, one line.
# --------------------------------------------------------------------------- #
def notice(audience: str, kind: str, total: int = 1) -> dict:
    return {"v": 1, "emitter": kind, "instance": "2026-12-06T17:03:22.123Z-9f2c01ab",
            "audience": audience, "kind": kind, "period_s": 30, "status": "ok",
            "as_of": "2026-12-06T18:40:00.000Z", "fragment": f"{total} {kind}", "total": total,
            "items": [{"id": f"m{n}", "since": "2026-12-06T18:30:00.000Z", "when": "after",
                       "after_s": 900, "text": ""} for n in range(total)]}


def notice_at(name: str) -> dict:
    """The frame for a message name; for a wrong name one that is right in itself."""
    parts = name.split("/")
    return notice(*parts[1:]) if len(parts) == 3 else notice("agent-a", "mail")


def raw_line(name: str, typ: str, value) -> bytes:
    """One raw line of a child."""
    obj = {"ns": name, "type": typ.lower(), "src": "", "ts": 0, "scope": "auto", "seq": 0}
    obj.update({"val": value} if typ != "EVENT" else {"evt": "said", "data": value})
    return (json.dumps(obj) + "\n").encode()


# --------------------------------------------------------------------------- #
# Waiting: always for something, and always with a limit.
# --------------------------------------------------------------------------- #
def within(limit: float, call, *args):
    """``(result, seconds)`` of ``call``; a failure when it hasn't returned after ``limit``."""
    box: dict = {}

    def run():
        try:
            box["result"] = call(*args)
        except BaseException as exc:             # noqa: BLE001 - raised again below
            box["error"] = exc
    began = time.monotonic()
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(limit)
    took = time.monotonic() - began
    assert not thread.is_alive(), f"the host still waits after {limit} s"
    if "error" in box:
        raise box["error"]
    return box["result"], took


def gone(proc: psutil.Process) -> bool:
    try:
        return not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def hang(pid: int) -> None:
    """Stop the process, as one that hangs, and wait until it stands."""
    os.kill(pid, signal.SIGSTOP)
    assert wait_for(lambda: psutil.Process(pid).status() == psutil.STATUS_STOPPED, LONG)


def end(pid: "int | None") -> None:
    """End our own child by its number, also one that is stopped."""
    if pid is None:
        return
    try:
        proc = psutil.Process(pid)
        if proc.ppid() != os.getpid():
            return
        proc.kill()
    except psutil.NoSuchProcess:
        return
    assert wait_for(lambda: gone(proc), LONG), f"process {pid} is left"


def read_lines(path) -> list:
    """The whole lines that a child has written so far."""
    path = Path(path)
    text = path.read_text() if path.exists() else ""
    return [json.loads(x) for x in text[:text.rfind("\n") + 1].splitlines()]


# --------------------------------------------------------------------------- #
# Links: the ``socketpair`` argument of a SubprocessPlugin.
# --------------------------------------------------------------------------- #
class WatchedLink:
    """The usual pair. It can tell how many bytes the child hasn't read yet."""

    def __call__(self):
        host_end, child_end = R.make_socketpair()
        self._copy = child_end.dup()
        return host_end, child_end

    def unread(self) -> int:
        raw = fcntl.ioctl(self._copy.fileno(), termios.FIONREAD, b"\0" * 4)
        return struct.unpack("i", raw)[0]

    def close(self) -> None:
        """Give up the copy: from here on the link ends with the child, as it does in use."""
        self._copy.close()


class DeafLink:
    """The child gets an end of another pair, so that nobody reads what the host writes."""

    def __call__(self):
        host_end, self._far = R.make_socketpair()
        self._near, child_end = R.make_socketpair()
        return host_end, child_end

    def close(self) -> None:
        self._far.close()
        self._near.close()


class SlowLink:
    """A link that takes ``share`` bytes for the child, then pauses, and goes on."""

    def __init__(self, share: int, pause: float):
        self.share, self.pause = share, pause
        self._over = threading.Event()

    def __call__(self):
        host_end, self._near = R.make_socketpair()
        self._far, child_end = R.make_socketpair()
        for src, dst, share in ((self._near, self._far, self.share), (self._far, self._near, 0)):
            threading.Thread(target=self._pump, args=(src, dst, share), daemon=True).start()
        return host_end, child_end

    def _pump(self, src, dst, share) -> None:
        taken = 0
        try:
            while data := src.recv(4096):
                dst.sendall(data)
                taken += len(data)
                if share and taken >= share:
                    self._over.wait(self.pause)
                    taken = 0
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass                                 # an end is closed: the link is over

    def close(self) -> None:
        self._over.set()
        for end_ in (self._near, self._far):
            try:
                end_.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            end_.close()


# --------------------------------------------------------------------------- #
# Plug-ins in their own process, without a manager.
# --------------------------------------------------------------------------- #
class Bench:
    """One host bus, and the plug-ins that a test starts on it."""

    def __init__(self, root: Path):
        self.root, self.bus = root, ComposeIOBus(bus_id="host")
        self.heard: list = []                    # what plug-ins put on the bus
        self._plugins: list = []
        self._links: list = []
        self._tags = 0
        self.bus.on_message(self._hear)

    def _hear(self, msg) -> None:
        if msg.source != "test":
            state = msg.type.name == "STATE"
            self.heard.append((msg.namespace, msg.type.name, msg.value if state else msg.data))

    def start(self, domain="printer", *, link=None, config=None, **new) -> R.SubprocessPlugin:
        """Start the plug-in. ``new`` holds the arguments that PHOST-API adds."""
        src = package(self.root, manifest(domain))
        states = {(f"plugins/{domain}/s{n}", "STATE") for n in range(20)}
        if link is not None:
            new["socketpair"] = link
        new.setdefault("start_timeout", LONG)
        plugin = R.SubprocessPlugin(
            domain=domain, entry=f"{domain}.plugin:P", sys_path=[str(src)],
            config=config or {"out": str(self.out(domain))}, bus=self.bus,
            publishes={(f"plugins/{domain}/{n}", "EVENT") for n in ("done", "pong")},
            subscribes={(f"plugins/{domain}/{n}", "EVENT") for n in ("do", "job")}
            | {("plugins/shared/ping", "EVENT")} | states,
            on_status=lambda status: None, **new)
        self._plugins.append(plugin)
        if link is not None:
            self._links.append(link)
        within(LONG, plugin.start)
        return plugin

    def running(self, domain="printer", **kw) -> R.SubprocessPlugin:
        plugin = self.start(domain, **kw)
        assert plugin.status == "running", plugin.status
        return plugin

    def jammed(self, **new) -> R.SubprocessPlugin:
        """A hung plug-in whose link is full of an event of 1 MB: all later messages wait."""
        link = WatchedLink()
        plugin = self.running(link=link, **new)
        assert wait_for(lambda: link.unread() == 0, LONG)
        hang(plugin.pid)
        self.job({"blob": "x" * BIG})
        assert wait_for(lambda: link.unread() > 0, LONG), "the event of 1 MB isn't sent"
        link.close()
        return plugin

    # ---- what the host sends --------------------------------------------- #
    def send(self, *messages) -> None:
        """Publish ``(name, TYPE, value)`` in order; a failure when the host has to wait."""
        def publish():
            for name, typ, value in messages:
                if typ == "STATE":
                    self.bus.publish_state(name, value, source="test")
                else:
                    self.bus.publish_event(name, "e", value, source="test")
        within(LONG, publish)

    def job(self, *data, domain="printer") -> None:
        self.send(*((f"plugins/{domain}/job", "EVENT", d) for d in data))

    def do(self, domain="printer", **order) -> None:
        """Have the plug-in do something, and wait until the host has taken in all of it.
        ``raw``: lines to write past its filter. ``say``: messages to publish as usual."""
        self._tags += 1
        order["tag"] = self._tags
        if "raw" in order:
            path = self.root / f"raw-{self._tags}"
            path.write_bytes(b"".join(order["raw"]))
            order["raw"] = str(path)
        self.send((f"plugins/{domain}/do", "EVENT", order))
        done = (f"plugins/{domain}/done", "EVENT", {"tag": self._tags})
        assert wait_for(lambda: done in self.heard, LONG), f"{domain} didn't do it"

    # ---- what arrived ----------------------------------------------------- #
    def out(self, domain="printer") -> Path:
        return self.root / f"{domain}.out"

    def got(self, domain="printer") -> list:
        """``[name, TYPE, value]`` of each message at the plug-in; ``["stop"]`` at its end."""
        return read_lines(self.out(domain))

    def got_until(self, last, domain="printer") -> list:
        """All that came up to ``last`` (which is sent here), without it."""
        self.job(last, domain=domain)
        final = [f"plugins/{domain}/job", "EVENT", last]
        assert wait_for(lambda: final in self.got(domain), LONG), self.got(domain)[-3:]
        lines = self.got(domain)
        assert lines[-1] == final, "something came after the last message"
        return lines[:-1]

    # ---- the end ---------------------------------------------------------- #
    def close(self) -> None:
        for plugin in self._plugins:             # first all processes, then the rest
            end(plugin.pid)
        for link in self._links:
            link.close()
        for plugin in self._plugins:
            if plugin.pid is not None:
                within(LONG, plugin.stop)


@pytest.fixture
def bench(tmp_path):
    made = Bench(tmp_path)
    try:
        yield made
    finally:
        made.close()


@contextmanager
def host_clock(publish, interval=0.1):
    """``publish`` on the host's own clock, as PHOST-SEAM says."""
    clock = shared_clock()
    clock.attach(publish, interval=interval)
    try:
        yield
    finally:
        clock.detach(publish)


# --------------------------------------------------------------------------- #
# A manager, and what an operator does with it.
# --------------------------------------------------------------------------- #
class GateHost(TestHost):
    """A host whose gate answers ``decision``. For a domain in ``hold`` it waits first."""

    __test__ = False

    def __init__(self, root, level="subprocess"):
        super().__init__(root, level)
        self.decision = "granted"
        self.hold: "dict[str, threading.Event]" = {}
        self.waits = threading.Event()

    def consent_gate(self, request):
        self.gate_calls.append(request)
        if request.domain in self.hold:
            self.waits.set()
            assert self.hold[request.domain].wait(LONG)
        if self.decision == "raises":
            raise RuntimeError("the gate broke")
        return ConsentDecision(self.decision, "op")

    @property
    def asked(self) -> list:
        return [request.domain for request in self.gate_calls]


class Desk:
    """A host with its manager; ``again`` is the same host after a restart."""

    def __init__(self, root: Path, level="subprocess", state=None, **new):
        self.root, self.level = root, level
        self.state = Path(state) if state is not None else root / "state"
        self._made: list = []
        self.again(**new)

    def again(self, **new) -> None:
        self._end_all()
        self.host = GateHost(self.state, self.level)
        self.pm = PluginManager(self.host, **new)
        self._made.append(self.pm)

    def _end_all(self) -> None:
        for pm in self._made:
            for domain in pm.installs.domains():
                run = pm.running(domain)
                end(run.pid if run is not None else None)
            within(LONG, pm.close)
        self._made.clear()

    def close(self) -> None:
        for event in self.host.hold.values():
            event.set()
        self._end_all()

    def source(self, domain="printer", version="1.0.0", notices=None, contract="0.6") -> Path:
        return package(self.root, manifest(domain, version, notices, contract))

    def install(self, src) -> None:
        prompt = self.pm.prepare_install(src)
        self.pm.install(src, consented_sha256=prompt.manifest_sha256, operator="op",
                        accepted=True)

    def update(self, src):
        prompt = self.pm.prepare_upgrade(src)
        self.pm.upgrade(src, consented_sha256=prompt.manifest_sha256, operator="op",
                        accepted=True)
        return prompt

    def enable(self, domain="printer") -> Path:
        """Run the plug-in; the result is the file that it writes into."""
        out = self.root / f"{domain}.out"
        self.pm.configure(domain, {"out": str(out)}, operator="op")
        assert self.pm.enable(domain, operator="op") == "running"
        return out


@pytest.fixture
def desk(tmp_path):
    """Make a Desk: ``desk(level=..., **new arguments of PluginManager)``."""
    made: list = []

    def make(**kw) -> Desk:
        made.append(Desk(tmp_path, **kw))
        return made[-1]
    try:
        yield make
    finally:
        for one in made:
            one.close()


__all__ = ["BIG", "LOGGER", "LONG", "Bench", "DeafLink", "Desk", "GateHost", "SlowLink",
           "WatchedLink", "bench", "desk", "end", "gone", "hang", "host_clock", "manifest",
           "notice", "notice_at", "package", "raw_line", "read_lines", "within"]
