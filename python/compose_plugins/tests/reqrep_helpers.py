"""Shared helpers for the tests of request and reply, layer 1 ([SPEC:REQREP-REQUEST-REPLY],
contract 0.7; CMP-REQREP-TEST-SEAMS).

Two benches. :class:`Bench` is a ``RequestHost`` (or a ``PluginManager`` with no plug-in) over
one bus, with a fake wall clock and the COLLECTOR, in one process: its decisions are waited for
with :meth:`Bench.settle`, which runs a no-op on the dispatch thread behind everything handed to
it, so no test sleeps for a decision. :class:`Desk` is a ``PluginManager`` over a test host with
REAL child plug-ins, installed and enabled as an operator does, built from :data:`PLUGIN`.

The COLLECTOR is the one witness of "seen on the bus" and "never on the bus": an in-process
subscriber of ``verbs/*`` and ``replies/*`` and an ``on_message`` callback, each recording every
message there in order. ``test_collector_sees_a_message`` is its own negative control.
"""
from __future__ import annotations

import gc
import itertools
import json
import os
import signal
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import psutil
from pydantic import BaseModel

from composebus.bus import ComposeIOBus
from compose_plugins.lifecycle import PluginManager
from compose_plugins.runner import make_socketpair
from compose_plugins.requests import Asker, Owner, RequestHost, request_namespace, utc_text
from phost_helpers import end, hang, read_lines
from wave2_helpers import TestHost, wait_for

LONG = 60.0
VERB = "decision_file"
#: What an AF_UNIX link of a child takes in, in each direction, before the host's writer has to wait for the
#: child to read. The tests that stop a child (SIGSTOP) and then count which requests are ``written``, ``writing``
#: or ``queued`` are made for a link of about this size; the kernel's own default is 8 KiB on macOS and 208 KiB on
#: Linux (net.core.wmem_default), so a test that left the size to the kernel passed on one and failed on the
#: other. ``Desk`` pins it; a test of its own link does the same (``test_reqrep_writer_queue_limit.py``).
LINK_BYTES = 8192
#: the repository's knob for the long run (``test_bounds_fuzz.py``): FUZZ_SCALE times the trials,
#: seeds and cycles of the sweeps of request and reply; the default run is 1, the long run 20
SCALE = int(os.environ.get("FUZZ_SCALE", "1"))
T0 = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)


class Clock:
    """The test's wall clock: it moves only by ``step``."""

    def __init__(self, start: "datetime | None" = None):
        self.now = start or T0

    def __call__(self) -> datetime:
        return self.now

    def step(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class Collector:
    """Every message on ``verbs/*`` and ``replies/*`` of ``bus``, in order: (name, value)."""

    def __init__(self, bus):
        self.seen: "list[tuple[str, Any]]" = []
        self.heard: "list[tuple[str, Any]]" = []         # what on_message hears there
        bus.subscribe_pattern("verbs/*", self._hear)
        bus.subscribe_pattern("replies/*", self._hear)
        bus.on_message(self._message)

    def _hear(self, name, new, old) -> None:
        self.seen.append((name, new))

    def _message(self, msg) -> None:
        if msg.namespace.startswith(("verbs/", "replies/")):
            self.heard.append((msg.namespace, msg.value))

    def on(self, name: str) -> list:
        return [value for n, value in self.seen if n == name]

    def requests(self, verb: str = VERB) -> list:
        return self.on(request_namespace(verb))

    def has(self, key: str, value: Any) -> bool:
        """Whether any message seen carries ``key`` with ``value``."""
        return any(isinstance(v, dict) and v.get(key) == value for _, v in self.seen)


def asked(request_id: str, verb: str = VERB, *, deadline: "datetime | None" = None,
          now: datetime = T0, payload: "dict | None" = None, **more) -> dict:
    """An asker's message, as a raw publisher writes it; ``more`` adds or replaces fields."""
    when = deadline if deadline is not None else now + timedelta(seconds=300)
    body = {"v": 1, "request_id": request_id,
            "deadline": when if when is DROP else utc_text(when), "verb": verb,
            "payload": {} if payload is None else payload}
    body.update(more)
    return {k: v for k, v in body.items() if v is not DROP}


DROP = object()


class TOwner(Owner):
    """An Owner whose handle the test blocks, counts or makes raise."""

    def __init__(self, verb: str = VERB, link=None, mode: str = "answer"):
        self.verb, self.mode = verb, mode
        self.handled: list = []
        self.release = threading.Event()
        self.running = 0
        self.overlap = False
        super().__init__(link)

    def handle(self, request):
        self.running += 1
        self.overlap = self.overlap or self.running > 1
        try:
            self.handled.append(request)
            if self.mode == "block":
                assert self.release.wait(LONG)
            if self.mode == "hang":
                self.release.wait()
            if self.mode == "raise":
                raise RuntimeError("the handler raised")
            if self.mode == "big":
                return {"blob": "x" * 70_000}
            return {"ok": True, "rid": request.request_id}
        finally:
            self.running -= 1


class Raw:
    """A carried peer that publishes by hand, through the host's guard, and records what the
    host writes to it."""

    def __init__(self, host: RequestHost, stamp: str):
        self.link = host.carry(stamp)
        self.got: list = []
        if self.link.reply_to:
            self.link.listen(self.link.reply_to, self.got.append)

    def send(self, request_id: str, verb: str = VERB, **fields) -> None:
        now = fields.pop("now", T0)
        self.link.publish(request_namespace(verb), asked(request_id, verb, now=now, **fields))

    def publish(self, name: str, body: Any) -> None:
        self.link.publish(name, body)

    def outcomes(self) -> "list[tuple[str, str | None]]":
        return [(m["outcome"], m.get("reason")) for m in self.got]


class Bench:
    """One host over one bus in one process, with a fake wall clock and the collector."""

    def __init__(self, host: "RequestHost | None" = None, **kw):
        self.clock = Clock()
        if host is None:
            self.bus = ComposeIOBus(bus_id="bus-main")
            host = RequestHost(self.bus, name="main", **kw)
        else:
            self.bus = host._the_bus()
        self.host = host
        host.wall = self.clock
        self.collector = Collector(self.bus)
        self.allowed: "set[tuple[str, str]]" = set()
        host.set_may_ask(2, lambda stamp, verb, verified: (stamp, verb) in self.allowed or
                         ("*", verb) in self.allowed)

    def allow(self, stamp: str = "*", verb: str = VERB) -> None:
        self.allowed.add((stamp, verb))

    def owner(self, verb: str = VERB, mode: str = "answer") -> TOwner:
        owner = TOwner(verb, mode=mode)
        self.host.register_owner(owner)
        return owner

    def raw(self, stamp: str = "harness:agent-7") -> Raw:
        return Raw(self.host, stamp)

    def asker(self, stamp: str = "harness:agent-7") -> Asker:
        asker = Asker(self.host.carry(stamp))
        asker.wall = self.clock
        return asker

    def request(self, request_id: str, verb: str = VERB, carrier: str = "harness:agent-7",
                **kw):
        kw.setdefault("deadline", self.clock() + timedelta(seconds=300))
        return self.host.request(carrier, verb, kw.pop("payload", {}), request_id=request_id,
                                 **kw)

    def settle(self) -> None:
        """Wait until the dispatch thread has decided everything handed to it so far."""
        self.host._call(lambda: None)

    def step(self, seconds: float) -> None:
        """Move the wall clock and let the host end what is due."""
        self.clock.step(seconds)
        self.host._call(self.host._expire_due)

    def wait_handled(self, owner: TOwner, count: int) -> None:
        assert wait_for(lambda: len(owner.handled) >= count, LONG), owner.handled

    def close(self) -> None:
        self.host.close()
        gc.collect()                    # as Desk.close: leave no descriptor to the next test


# --------------------------------------------------------------------------- #
# The plug-in for the tests with real children. "@" is its domain.
# --------------------------------------------------------------------------- #
PLUGIN = '''\
"""A plug-in for the tests of request and reply: an owner, an asker, or a raw publisher."""
import json
import os
import socket
import threading
import time
from typing import ClassVar

from pydantic import BaseModel

from composebus.plugin import ComposePlugin
from compose_plugins.requests import Asker, Owner

DO, JOB, STATE, DONE = "plugins/@/do", "plugins/@/job", "plugins/@/s", "plugins/@/done"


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


class _Owner(Owner):
    def __init__(self, plugin, link):
        self.verb, self.plugin = plugin.config.verb, plugin
        super().__init__(link)

    def handle(self, request):
        p = self.plugin
        p._write("handle", request.request_id, request.stamped_by, request.bus_id,
                 request.reply_to, request.idem_key, request.verb, request.stamp_verified,
                 request.deadline.isoformat())
        if p.config.mode == "block":
            while not os.path.exists(p.config.out + ".go"):
                time.sleep(0.02)
        if p.config.mode == "silent":
            while True:
                time.sleep(1)
        if p.config.mode == "raise":
            raise RuntimeError("the handler raised")
        if p.config.mode == "big":
            return {"blob": "x" * 70000}
        return {"ok": True, "rid": request.request_id}


class P(ComposePlugin):
    class Config(BaseModel):
        out: str = ""
        mode: str = ""
        verb: str = ""

    name = "@"
    publishes = [DONE]
    subscribes = [DO, JOB, STATE]
    bus_types: ClassVar[dict] = {DONE: "EVENT", DO: "EVENT", JOB: "EVENT", STATE: "STATE"}

    def start(self, bus):
        self._bus = bus
        self._lock = threading.Lock()
        self._out = open(self.config.out, "a") if self.config.out else None
        link = getattr(self, "request_link", None)
        self._write("start", None if link is None else link.reply_to)
        self.owner = _Owner(self, link) if link is not None and self.config.mode else None
        self.asker = Asker(link) if link is not None else None
        bus.on_message(self._on)

    def _write(self, *line):
        if self._out is not None:
            with self._lock:
                self._out.write(json.dumps(line) + "\\n")
                self._out.flush()

    def _on(self, msg):
        if msg.source in ("_host", "test") and msg.namespace == DO:
            threading.Thread(target=self._do, args=(dict(msg.data),), daemon=True).start()
        elif msg.source == "_host" and msg.namespace.startswith(("verbs/", "replies/")):
            value = msg.value if isinstance(msg.value, dict) else {}
            self._write("saw", msg.namespace, value.get("request_id"), value.get("outcome"))

    def _do(self, order):
        if "ask" in order:
            o = self.asker.ask(**order["ask"])
            self._write("outcome", order.get("tag"), o.outcome, o.reason, o.reached, o.stops,
                        o.payload, o.text)
        for name, value in order.get("say", ()):
            self._bus.publish_state(name, value)
        if "raw" in order:
            with open(order["raw"], "rb") as fh:
                write_raw(fh.read())
        self._write("done", order.get("tag"))

    def stop(self):
        self._write("stop")
'''


class Config(BaseModel):
    out: str = ""
    mode: str = ""
    verb: str = ""


CONFIG_SCHEMA = Config.model_json_schema()


def manifest(domain: str, verbs: "dict | None" = None, contract: str = "0.7",
             version: str = "1.0.0", floor: str = "inprocess") -> dict:
    """The built manifest of :data:`PLUGIN`; without the key ``verbs`` when it is None."""
    out = {
        "contract": contract, "domain": domain, "name": domain.capitalize(), "version": version,
        "description": "A plug-in for the tests of request and reply.",
        "documentation": f"https://example.invalid/{domain}", "requirements": [],
        "run": {"form": "python", "entry": f"{domain}.plugin:P"},
        "isolation_floor": floor, "hosts": {"testhost": {}},
        "config_schema": CONFIG_SCHEMA,
        "bus": {"publishes": [{"namespace": f"plugins/{domain}/done", "type": "EVENT"}],
                "subscribes": [{"namespace": f"plugins/{domain}/do", "type": "EVENT"},
                               {"namespace": f"plugins/{domain}/job", "type": "EVENT"},
                               {"namespace": f"plugins/{domain}/s", "type": "STATE"}]}}
    if verbs is not None:
        out["verbs"] = verbs
    return out


def package(root: Path, data: dict) -> Path:
    domain = data["domain"]
    top = Path(root) / f"src-{len(list(Path(root).glob('src-*')))}-{domain}"
    (top / domain).mkdir(parents=True)
    (top / domain / "__init__.py").write_text("")
    (top / domain / "plugin.py").write_text(PLUGIN.replace("@", domain))
    (top / "manifest.json").write_text(json.dumps(data, indent=2) + "\n")
    return top


def pinned_socketpair() -> "tuple[socket.socket, socket.socket]":
    """``runner.make_socketpair()`` with both ends held to LINK_BYTES, whatever the kernel's default is."""
    host_end, child_end = make_socketpair()
    for end_ in (host_end, child_end):
        end_.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, LINK_BYTES)
        end_.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, LINK_BYTES)
    return host_end, child_end


def link_capacity(socketpair=pinned_socketpair) -> int:
    """The bytes that ``socketpair()``'s host end takes in while its far end reads nothing."""
    host_end, child_end = socketpair()
    try:
        host_end.setblocking(False)
        total = 0
        while True:
            try:
                total += host_end.send(b"x" * 4096)
            except BlockingIOError:
                return total
    finally:
        host_end.close()
        child_end.close()


class Desk:
    """A PluginManager over a test host, with real children and the collector. The links of its
    children are held to LINK_BYTES (see there)."""

    _tags = itertools.count(1)

    def __init__(self, root: Path, level: str = "subprocess", host=None, **pm_kw):
        self.root = Path(root)
        self.host = host or TestHost(self.root / "state", level)
        self.pm = PluginManager(self.host, **pm_kw)
        self.pm._link_limits["socketpair"] = pinned_socketpair
        self.bus = self.host.bus()
        self.collector = Collector(self.bus)
        self.clock = Clock(datetime.now(timezone.utc).replace(microsecond=0))
        self.allowed: "set[tuple[str, str]]" = set()
        self.pm.set_may_ask(2, lambda stamp, verb, verified: (stamp, verb) in self.allowed)

    def source(self, domain: str, verbs: "dict | None" = None, **kw) -> Path:
        return package(self.root, manifest(domain, verbs, **kw))

    def install(self, src: Path) -> None:
        prompt = self.pm.prepare_install(src)
        self.pm.install(src, consented_sha256=prompt.manifest_sha256, operator="op",
                        accepted=True)

    def update(self, src: Path):
        prompt = self.pm.prepare_upgrade(src)
        self.pm.upgrade(src, consented_sha256=prompt.manifest_sha256, operator="op",
                        accepted=True)
        return prompt

    def add(self, domain: str, verbs: "dict | None" = None, *, mode: str = "",
            verb: str = VERB, **how) -> Path:
        """Install (and enable) a plug-in; the result is the file it writes into. ``how``:
        ``contract`` ("0.7"), ``floor`` ("inprocess"), ``enable`` (True)."""
        enable = how.pop("enable", True)
        self.install(self.source(domain, verbs, **how))
        out = self.root / f"{domain}.out"
        self.pm.configure(domain, {"out": str(out), "mode": mode, "verb": verb}, operator="op")
        if enable:
            assert self.pm.enable(domain, operator="op") == "running", self.pm.status(domain)
            assert wait_for(lambda: any(x[0] == "start" for x in read_lines(out)), LONG)
        return out

    def lines(self, domain: str, what: "str | None" = None) -> list:
        got = read_lines(self.root / f"{domain}.out")
        return got if what is None else [x for x in got if x[0] == what]

    def do(self, domain: str, wait: bool = True, **order) -> int:
        tag = next(self._tags)
        self.bus.publish_event(f"plugins/{domain}/do", "do", {"tag": tag, **order},
                               source="test")
        if wait:
            assert wait_for(lambda: ["done", tag] in self.lines(domain), LONG), \
                self.lines(domain)
        return tag

    def outcome(self, domain: str, tag: int) -> list:
        assert wait_for(lambda: [x for x in self.lines(domain, "outcome") if x[1] == tag],
                        LONG), self.lines(domain)
        return [x for x in self.lines(domain, "outcome") if x[1] == tag][0]

    def pid(self, domain: str) -> int:
        return self.pm.running(domain).pid

    def hang(self, domain: str) -> None:
        hang(self.pid(domain))

    def settle(self) -> None:
        self.pm._call(lambda: None)

    def request(self, request_id: str, verb: str = VERB, carrier: str = "harness:t", **kw):
        kw.setdefault("deadline", self.pm.wall() + timedelta(seconds=300))
        return self.pm.request(carrier, verb, kw.pop("payload", {}), request_id=request_id,
                               **kw)

    def close(self) -> None:
        for domain in self.pm.installs.domains():
            run = self.pm.running(domain)
            pid = run.pid if run is not None else None
            if pid is not None:
                try:
                    os.kill(pid, signal.SIGCONT)    # a stopped child ends too
                except OSError:
                    pass
            end(pid)
        self.pm.close()
        # the runs, links and pipes of this host stand in reference cycles: collect them now, so
        # that their descriptors are not left open for the tests that come after (a child that
        # looks for its link among the low descriptor numbers would not find it)
        gc.collect()


def quick_start_bound(monkeypatch, seconds: float) -> None:
    """A start's bound of ``seconds`` for the in-process runs a test starts (15 s otherwise): for a
    test that holds the host's hook on purpose and so waits out a start's bound, whose length is
    not what it tests."""
    from compose_plugins.runner import InprocessPlugin
    monkeypatch.setattr(InprocessPlugin, "start_timeout", seconds, raising=False)


def gone(pid: int) -> bool:
    try:
        p = psutil.Process(pid)
        return not p.is_running() or p.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def within_s(limit: float, start: float) -> bool:
    return time.monotonic() - start <= limit


# --------------------------------------------------------------------------- #
# Real time in the tests of request and reply: the approved places for a margin.
#
# A test of this family compares a reading of a clock with a margin of time only in one of the
# helpers below. The guard (test_reqrep_no_wall_clock_margin.py) fails on such a comparison
# outside them IN THE SHAPES IT FOLLOWS, which its docstring lists, with the shapes it does not
# see; a comparison in a shape it does not follow passes it. The classes:
#   A  a scene set up by real time: judge by the order the test OBSERVED (stamps it recorded, a
#      state it waited for), and count the trials that qualified (:class:`Trials`).
#   B  the host's own judgement of time: the host's clock is the test's (``host.wall = Clock()``,
#      ``Bench``; a ``Desk`` frozen with ``desk.pm.wall = desk.clock``), so nothing is left to
#      beat. A frozen clock proves only that an ending did NOT come from the request's deadline;
#      it does not prove the ending was prompt. Promptness is class P.
#   C  a liveness bound (``result(LIVENESS_S)``, ``join(LIVENESS_S)``): a limit that ends a hang,
#      not a margin; any limit of LIVENESS_S or more.
#   P  promptness ("at once", "does not wait"): where the ending is decided on the caller's
#      thread, by order (``future.done()`` right after the call returns, no clock); else a
#      real-time bound with a CONTROL measured in the same test (:func:`bounded_by_control`).
#      The control NEVER calls the operation the test calls prompt: it is a neutral operation
#      of the same machinery (:func:`dispatch_round_trip`, :func:`thread_round_trip`, a plain
#      sleep's overshoot; for a child, the link's ``do`` round trip, :func:`link_round_trip`,
#      where the operation timed is not that round trip), so a fault that slows that operation
#      every time is not in the control. The figure allowed (1 s where a test says "at once") is the promise of THESE
#      TESTS' text; no specification in the .lts corpus states it. :func:`inside_hold` only
#      says "did not wait out the hold", and is never the only bound where a smaller one is
#      promised.
#   R  a ratio or a lower bound of timings (:func:`at_least`, :func:`same_cost`).
# --------------------------------------------------------------------------- #
LIVENESS_S = 30.0


def control_s(path, runs: int = 3, setup=None) -> float:
    """Class P. The best of ``runs`` timings, in seconds, of ``path()`` (``path(setup())`` when
    ``setup`` is given: only ``path`` is timed), taken in the same run. ``path`` is the CONTROL
    of a promptness bound and must not call the operation the test bounds (see the block
    above): a fault that slows that operation every time would slow the control as much, and
    the bound would grow with it. The best of three keeps one stall of the control from
    widening the bound."""
    best = None
    for _ in range(runs):
        args = () if setup is None else (setup(),)
        start = time.monotonic()
        path(*args)
        took = time.monotonic() - start
        best = took if best is None else min(best, took)
    return best


def dispatch_round_trip(host) -> float:
    """Class P, a NEUTRAL control: the best of three round trips of ``host``'s own dispatch
    thread with nothing queued (``host._call(lambda: None)``, what :meth:`Bench.settle` and
    :meth:`Desk.settle` run), on an open host. It makes no request and no close, resume,
    refusal, lock take or wait, so a fault that slows one of those every time is not in it; it
    is the two thread hand-overs of the machinery the timed call also goes through."""
    return control_s(lambda: host._call(lambda: None))


def link_round_trip(desk: "Desk", domain: str) -> float:
    """Class P, the control of a CHILD path: the best of three ``do`` round trips of ``domain``'s
    link (an order written to the child, and its ``done`` line read back from the child's file),
    polled every 2 ms so that the poll does not stand in for the link (:meth:`Desk.do` polls every
    50 ms). It holds no request, answer, ending, nor read of the child's exit or stuck end, so it
    is neutral for a timed call that is one of those; the child's own scheduling is in it."""
    def path():
        tag = desk.do(domain, wait=False)
        give_up = time.monotonic() + LONG
        while ["done", tag] not in desk.lines(domain):
            assert time.monotonic() < give_up, desk.lines(domain)
            time.sleep(0.002)
    return control_s(path)


def thread_round_trip() -> float:
    """Class P, a NEUTRAL control for a timed call that is a thread's start and join: the best of
    three starts and joins of a thread that does nothing."""
    def path():
        thread = threading.Thread(target=lambda: None, daemon=True)
        thread.start()
        thread.join(LIVENESS_S)
        assert not thread.is_alive(), "a thread that does nothing did not end"
    return control_s(path)


def inside_hold(took: float, hold_s: float, what: str = "the call") -> None:
    """Class P, the weaker half. ``took`` seconds are the time ``what`` took while a hold of
    ``hold_s`` real seconds stood in its way (a thread join of the host, a hook the test holds):
    it came back inside half of that hold, so it did not wait the hold out. It says nothing of a
    smaller promise: pair it with :func:`bounded_by_control` wherever the test promises one."""
    assert took < hold_s / 2, f"{what} took {took:.2f} s of a {hold_s:g} s hold it must not wait for"


def bounded_by_control(took: float, control: float, allowed: float, what: str = "the call",
                       factor: float = 5.0) -> None:
    """Class P (and R). ``took`` is the time ``what`` took; ``control`` a neutral control of the
    same run, in the same unit, that does not call the operation timed (see the block above);
    ``allowed`` the figure the test promises (1 s for "at once": the tests' own promise). The
    bound is ``allowed + factor * control``. A fault that adds more than that to the operation
    and not to the control is red. Where the control is near 0 (an in-process round trip: 0.000
    to 0.001 s measured on an idle Mac), the bound is ``allowed`` of wall clock on one reading,
    and a stall of more than ``allowed`` that falls on the timed call and not on the best of
    the control's three fails it."""
    limit = allowed + factor * control
    assert took <= limit, (f"{what} took {took:.3f}, over {allowed:g} + {factor:g} x its "
                           f"control {control:.3f} = {limit:.3f}")


def at_least(took: float, wait_s: float, what: str = "the call") -> None:
    """Class R. ``what`` waits ``wait_s`` seconds by its own design (a bound it gives up at): a load
    can only make the wait longer, so this lower bound cannot fail red for want of time."""
    assert took >= wait_s, f"{what} took {took:.2f} s, under the {wait_s:g} s it waits by design"


def same_cost(many: float, few: float, factor: float = 5.0) -> None:
    """Class R. Two timings taken one after the other, of work that should cost the same: the first
    is at most ``factor`` times the second. Take each as the best of several runs, so that a busy
    machine slows a run and not the best of them."""
    assert many <= factor * few, (many, few)


class Trials:
    """Class A. The trials of a test that sets a scene up by real time, each judged by what it
    observed: a trial whose precondition did not hold (the scene came late) is counted, not judged;
    :meth:`verdict` fails the test when fewer than ``floor`` trials qualified, so it never passes
    for want of any, and prints the counts."""

    def __init__(self, what: str, floor: int):
        self.what, self.floor = what, floor
        self.qualified = self.ambiguous = 0

    def count(self, qualifies: bool) -> bool:
        if qualifies:
            self.qualified += 1
        else:
            self.ambiguous += 1
        return qualifies

    @property
    def enough(self) -> bool:
        return self.qualified >= self.floor

    def verdict(self) -> None:
        print(f"{self.what}: qualifying {self.qualified}, ambiguous {self.ambiguous} "
              f"(floor {self.floor})")
        assert self.enough, (f"{self.what}: only {self.qualified} trials qualified "
                             f"({self.ambiguous} ambiguous); the floor is {self.floor}")


def quiet_probes(run) -> None:
    """End the poll of an in-process run, and wait until no probe of it is still under way, so that
    only the test's own ticks probe (a probe is under way while it has been asked for and not taken)."""
    run._stop.set()
    assert wait_for(lambda: run._newest == run._asked, LIVENESS_S), (run._newest, run._asked)


__all__ = ["Bench", "Clock", "Collector", "DROP", "Desk", "LINK_BYTES", "LIVENESS_S", "LONG", "Raw",
           "SCALE", "T0", "TOwner", "Trials", "VERB", "asked", "at_least", "bounded_by_control",
           "control_s", "dispatch_round_trip", "gone", "inside_hold", "link_capacity", "link_round_trip",
           "manifest", "package", "pinned_socketpair", "quick_start_bound", "quiet_probes",
           "same_cost", "thread_round_trip", "within_s"]
