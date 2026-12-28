"""The requests a plug-in in its own process sends from its ``stop()``, and the end of its link.

A child's peer takes no mark when its run's ``stop()`` returns (WHEN A STOPPED RUN ASKS NO MORE in
``compose_plugins.reqhost``). Its right to ask ends when the host closes the child's link, which
the stop does once it has reaped the child's process (THE END OF A LINK in
``compose_plugins.runner``). In the arms here, the requests the child sends from its ``stop()``
reach the host before that close and are decided under the grant they were sent with, with the
hand-off queue full or idle and the disable on the dispatch thread or on another; a line a process
the child left behind writes on the link after the close is never read; and a run whose
``stop()`` raised takes the mark.

Only public calls drive the child (its source gets lines in ``stop()``); the queue is filled through
``request()``, and its size is the test seam ``JOBS_MAX``, as in the other full-queue tests."""
from __future__ import annotations

import json
import threading
from datetime import timedelta
from pathlib import Path

import pytest

import reqrep_helpers
from compose_plugins.reqhost import RequestHost
from compose_plugins.requests import request_namespace
from reqrep_helpers import LONG, VERB, Desk, TOwner, asked
from wave2_helpers import wait_for

BOUND = 10.0
CYCLES = 10
_PLAIN_STOP = '    def stop(self):\n        self._write("stop")\n'


def _stop_sends(refused: int, k: int, pad: int = 0) -> str:
    """What the child's ``stop()`` adds: ``refused`` publishes the host's guard refuses, then
    ``k`` requests of its own (fire and forget, ``pad`` bytes of payload each), all before it
    returns."""
    return (
        '        from datetime import datetime, timedelta, timezone\n'
        '        from compose_plugins.requests import request_namespace, utc_text\n'
        '        when = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=300)\n'
        f'        for i in range({refused}):\n'
        '            self.request_link.publish("replies/nobody/x", {"i": i})\n'
        f'        for i in range({k}):\n'
        '            self.request_link.publish(request_namespace("decision_file"), {\n'
        '                "v": 1, "request_id": "bye-%d-" % i + os.urandom(8).hex(),\n'
        '                "verb": "decision_file", "deadline": utc_text(when),\n'
        f'                "payload": {{"p": "x" * {pad}}}}})\n')


#: what the child's stop() adds first for the leftover tests: a process of its own that keeps the
#: child's end of the link (``--fd`` of the runner) and outlives the child
_LEAVE_A_PROCESS = (
    '        import subprocess, sys\n'
    '        fd = int(sys.argv[sys.argv.index("--fd") + 1])\n'
    '        subprocess.Popen([sys.executable, self.config.out + ".leftover.py", str(fd),\n'
    '                          self.config.out], pass_fds=(fd,), stdin=subprocess.DEVNULL,\n'
    '                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n')

#: the process the child leaves: it writes its pid, waits for ``<out>.leftover-go``, writes the
#: bytes of ``<out>.frame`` on the link, records what the write did in ``<out>.sent`` and exits
_LEFTOVER = '''\
import os, socket, sys, time
fd, out = int(sys.argv[1]), sys.argv[2]
def put(name, text):
    with open(out + name + ".tmp", "w") as fh:
        fh.write(text)
    os.replace(out + name + ".tmp", out + name)
put(".leftover-pid", str(os.getpid()))
link = socket.socket(fileno=fd)
end = time.monotonic() + 120
while not os.path.exists(out + ".leftover-go") and time.monotonic() < end:
    time.sleep(0.01)
try:
    with open(out + ".frame", "rb") as fh:
        link.sendall(fh.read())
    put(".sent", "sent")
except OSError as exc:
    put(".sent", type(exc).__name__)
'''


def _child_with(monkeypatch, added: str) -> None:
    assert reqrep_helpers.PLUGIN.count(_PLAIN_STOP) == 1
    monkeypatch.setattr(reqrep_helpers, "PLUGIN",
                        reqrep_helpers.PLUGIN.replace(_PLAIN_STOP, _PLAIN_STOP + added))


class _Hold:
    """A ``may_ask`` hook that holds the dispatch thread for a request carried by ``harness:h``
    until ``go``, then runs ``act`` there (when set); one hold per :meth:`begin`."""

    def __init__(self, desk: Desk):
        self.entered, self.go, self.done = threading.Event(), threading.Event(), threading.Event()
        self.act = None
        desk.allowed.add(("harness:h", VERB))
        desk.pm.set_may_ask(3, self._hook)

    def _hook(self, stamp, verb, verified) -> bool:
        if stamp == "harness:h":
            self.entered.set()
            assert self.go.wait(LONG)
            if self.act is not None:
                self.act()
            self.done.set()
        return True

    def begin(self, desk: Desk, n: int) -> None:
        for event in (self.entered, self.go, self.done):
            event.clear()
        desk.request(f"h{n}", carrier="harness:h")
        assert self.entered.wait(BOUND), "the hook never held the dispatch thread"


def _fill(desk: Desk) -> list:
    """Fill the hand-off queue from this thread while the dispatch thread is held."""
    fillers = []
    while not desk.pm._jobs.full():
        fillers.append(desk.request(f"f{len(fillers)}", "no_such_verb", carrier="harness:f"))
    return fillers


def _byes(owner: TOwner) -> "list[str]":
    return [r.request_id for r in owner.handled if r.request_id.startswith("bye-")]


def _asker_desk(tmp_path, monkeypatch, added: str, full: bool) -> "tuple[Desk, TOwner]":
    _child_with(monkeypatch, added)
    if full:
        monkeypatch.setattr(RequestHost, "JOBS_MAX", 8)
    desk = Desk(tmp_path, level="subprocess")
    desk.add("asker", {"asks": [VERB]})
    owner = TOwner(VERB)
    desk.pm.register_owner(owner)
    desk.allowed.add(("harness:f", "no_such_verb"))
    return desk, owner


class _Cycles:
    """The disables of one test: what each returned (``got``) and the requests that filled the
    queue (``fillers``)."""

    def __init__(self, desk: Desk, full: bool):
        self.desk, self.full, self.hold = desk, full, _Hold(desk)
        self.got: list = []
        self.fillers: list = []

    def on_the_dispatch_thread(self, n: int) -> None:
        self.hold.act = lambda: self.got.append(self.desk.pm.disable("asker", operator="op"))
        self.hold.begin(self.desk, n)
        if self.full:
            self.fillers += _fill(self.desk)
        self.hold.go.set()
        assert self.hold.done.wait(BOUND), "the hook's disable never returned"

    def on_this_thread(self, n: int) -> None:
        """With the queue full: full when the disable starts, the dispatch thread held; it is let
        go half a second later, while the disable waits for room."""
        self.hold.act = None
        let_go = None
        if self.full:
            self.hold.begin(self.desk, n)
            self.fillers += _fill(self.desk)
            let_go = threading.Timer(0.5, self.hold.go.set)
            let_go.start()
        self.got.append(self.desk.pm.disable("asker", operator="op"))
        if let_go is not None:
            let_go.join(BOUND)
            assert self.hold.done.wait(BOUND)


@pytest.mark.parametrize("arm", [
    ("dispatch-thread", "full", 0, 1, 0), ("dispatch-thread", "full", 0, 2, 0),
    ("dispatch-thread", "full", 0, 3, 3000),
    ("dispatch-thread", "idle", 0, 2, 0), ("dispatch-thread", "idle", 3000, 1, 0),
    ("another-thread", "idle", 0, 2, 0), ("another-thread", "full", 0, 2, 0)],
    ids=["dispatch-thread-full-k1", "dispatch-thread-full-k2",
         "dispatch-thread-full-k3-more-than-one-read", "dispatch-thread-idle-k2",
         "dispatch-thread-idle-3000-refused-then-k1", "another-thread-idle-k2",
         "another-thread-full-k2"])
def test_every_request_a_child_sends_from_its_stop_is_delivered(arm, tmp_path, monkeypatch):
    """A child's ``stop()`` sends ``refused`` publishes the guard refuses and then ``k`` requests
    of its own, and returns; 10 cycles of enable and disable. The disable runs on the dispatch
    thread (a ``may_ask`` hook calls it while the plug-in's lock is free) or on another thread,
    with the hand-off queue full (``JOBS_MAX`` 8, filled while the dispatch thread is held) or
    idle. Every one of the ``k`` requests reached the host before it closed the child's link, so
    every one is decided under the plug-in's grant and reaches the owner; none is
    ``not-allowed``. (Under a mark taken when ``stop()`` returns, the full queue on the dispatch
    thread lets the reader hand off only the line it holds before the mark: with ``k`` 2, one of
    the two is refused every cycle.) ``more-than-one-read``: three requests of about 3,200 bytes,
    more than the host reads at once (8 KiB), so the link still holds bytes when the child is
    reaped while the reader waits for room: those are read after the close too. ``arm``: (where
    the disable runs, the queue, ``refused``, ``k``, the bytes of payload of each request)."""
    where, queue, refused, k, pad = arm
    desk, owner = _asker_desk(tmp_path, monkeypatch, _stop_sends(refused, k, pad), queue == "full")
    cycles = _Cycles(desk, queue == "full")
    disable = cycles.on_the_dispatch_thread if where == "dispatch-thread" else cycles.on_this_thread
    try:
        for n in range(CYCLES):
            if n:
                assert desk.pm.enable("asker", operator="op") == "running"
            disable(n)
        assert cycles.got == ["stopped"] * CYCLES, cycles.got
        assert wait_for(lambda: len(_byes(owner)) >= CYCLES * k, BOUND), \
            f"{len(_byes(owner))} of {CYCLES * k} requests sent from the child's stop() " \
            f"reached the owner; counts {desk.pm.counts()}"
        desk.settle()
        refused_now = desk.pm.counts()["not-allowed"]
        assert refused_now == 0, f"{refused_now} requests sent from the child's stop() were " \
                                 "refused not-allowed"
        assert len(set(_byes(owner))) == CYCLES * k
        assert all(f.result(BOUND).reason == "unknown-verb" for f in cycles.fillers)
        assert desk.pm.counts()["verbs-publishes-refused"] >= CYCLES * refused
    finally:
        cycles.hold.go.set()
        desk.close()


# --------------------------------------------------------------------------------------------- #
# A process the child left behind, which still holds the link
# --------------------------------------------------------------------------------------------- #
def _frame(desk: Desk, request_id: str) -> bytes:
    """One request of the plug-in, as the line its link carries."""
    body = asked(request_id, deadline=desk.pm.wall() + timedelta(seconds=300))
    return (json.dumps({"ns": request_namespace(VERB), "type": "state", "src": "x", "ts": 0,
                        "scope": "local", "seq": 0, "val": body}, separators=(",", ":"))
            + "\n").encode()


def _leftover_ready(out: Path) -> int:
    pid_file = Path(str(out) + ".leftover-pid")
    assert wait_for(pid_file.exists, BOUND), "the child left no process behind"
    return int(pid_file.read_text())


def _leftover_sends(out: Path) -> str:
    """Let the leftover write its line on the link; what the write did."""
    Path(str(out) + ".leftover-go").touch()
    sent = Path(str(out) + ".sent")
    assert wait_for(sent.exists, BOUND), "the leftover never wrote"
    return sent.read_text()


def _end_leftover(out: Path) -> None:
    """The leftover ends by itself: once let go it writes once and exits (and it gives up by
    itself after 120 s). No signal: its parent is gone, so its number could be a stranger's."""
    if Path(str(out) + ".leftover-pid").exists():
        Path(str(out) + ".leftover-go").touch()
        assert wait_for(Path(str(out) + ".sent").exists, BOUND), "the leftover did not end"


def _late_reaches_no_owner(desk: Desk, owner: TOwner) -> None:
    desk.settle()
    assert not wait_for(lambda: "late" in [r.request_id for r in owner.handled], 2.0), \
        "a line a process the child left behind wrote after the close reached the owner"
    assert "late" not in [m.get("request_id") for m in desk.collector.requests()]


def _prepared_leftover(desk: Desk, out: Path) -> None:
    Path(str(out) + ".leftover.py").write_text(_LEFTOVER)
    Path(str(out) + ".frame").write_bytes(_frame(desk, "late"))


def test_a_process_the_child_left_behind_sends_after_the_close_to_no_one(tmp_path, monkeypatch):
    """The child's ``stop()`` starts a process that keeps the child's end of the link, and
    returns; the child exits and the host reaps it. The host's reader for that link then ends,
    although the link's other end is still held, and its end is shut: the leftover's write
    after that fails (``BrokenPipeError``), and the request it carries reaches no owner and is
    not on the bus. The control: the same line, written by the running child onto its link,
    reaches the owner."""
    desk, owner = _asker_desk(tmp_path, monkeypatch, _LEAVE_A_PROCESS, full=False)
    out = tmp_path / "asker.out"
    try:
        _prepared_leftover(desk, out)
        control = tmp_path / "control.bin"
        control.write_bytes(_frame(desk, "control"))
        desk.do("asker", raw=str(control))
        assert wait_for(lambda: "control" in [r.request_id for r in owner.handled], BOUND)
        run = desk.pm.running("asker")
        assert desk.pm.disable("asker", operator="op") == "stopped"
        _leftover_ready(out)
        run._reader.join(BOUND)
        ended = not run._reader.is_alive()
        sent = _leftover_sends(out)
        _late_reaches_no_owner(desk, owner)
        assert ended, "the host's reader of the link never ended: a process the child left " \
                      "behind holds the link's other end"
        assert sent in ("BrokenPipeError", "ConnectionResetError"), \
            f"the leftover's write after the close did {sent!r}: the host's end is not closed"
        assert desk.pm.counts()["not-allowed"] == 0
    finally:
        _end_leftover(out)
        desk.close()


def test_a_line_a_leftover_writes_after_the_reap_is_not_read_while_the_reader_waits(
        tmp_path, monkeypatch):
    """The hand-off queue is full and a ``may_ask`` hook disables the child on the dispatch
    thread. The child's ``stop()`` starts a process that keeps the link, sends three requests of
    its own of about 3,200 bytes and returns: the host's reader reads the first and waits for
    room that only the dispatch thread can make, and the link still holds the other two (more
    than the host reads at once, 8 KiB). The stop reaps the child and closes the link; still on
    the dispatch thread, after the disable returned, the leftover writes a request on the link.
    The reader then goes on: the child's three requests, which reached the host before the
    close, reach the owner; the leftover's line, which came after it, is never read; and the
    reader ends."""
    desk, owner = _asker_desk(tmp_path, monkeypatch,
                              _LEAVE_A_PROCESS + _stop_sends(0, 3, 3000), full=True)
    out = tmp_path / "asker.out"
    try:
        _prepared_leftover(desk, out)
        run = desk.pm.running("asker")
        hold, got, sent = _Hold(desk), [], []

        def act() -> None:
            got.append(desk.pm.disable("asker", operator="op"))
            _leftover_ready(out)
            sent.append(_leftover_sends(out))      # the reader waits meanwhile, or has ended
        hold.act = act
        hold.begin(desk, 0)
        fillers = _fill(desk)
        hold.go.set()
        assert hold.done.wait(2 * BOUND), "the hook's disable never returned"
        assert got == ["stopped"], got
        assert wait_for(lambda: len(_byes(owner)) == 3, BOUND), \
            f"{len(_byes(owner))} of the child's 3 requests from stop() reached the owner; " \
            f"{desk.pm.counts()}"
        _late_reaches_no_owner(desk, owner)
        run._reader.join(BOUND)
        assert not run._reader.is_alive(), "the host's reader of the link never ended"
        assert desk.pm.counts()["not-allowed"] == 0, desk.pm.counts()
        assert all(f.result(BOUND).reason == "unknown-verb" for f in fillers)
        assert len(sent) == 1, sent
    finally:
        hold.go.set()
        _end_leftover(out)
        desk.close()


def test_a_child_whose_stop_raised_before_the_close_asks_no_more(tmp_path, monkeypatch):
    """The run's ``stop()`` raises before it reaps the child or closes the link (a test seam on
    the run object: the child goes on, and its link stays open). The stop did not return, so the
    plug-in's peer takes the mark as an in-process one does: a request the child sends on the
    link after the disable is refused ``not-allowed`` and reaches no owner. The control: the same
    line sent before the disable reaches the owner."""
    desk, owner = _asker_desk(tmp_path, monkeypatch, "", full=False)
    run = None
    try:
        for rid in ("before", "after"):
            (tmp_path / f"{rid}.bin").write_bytes(_frame(desk, rid))
        desk.do("asker", raw=str(tmp_path / "before.bin"))
        assert wait_for(lambda: "before" in [r.request_id for r in owner.handled], BOUND)
        run = desk.pm.running("asker")

        def stop() -> None:
            raise RuntimeError("the stop raised before it reaped the child")
        monkeypatch.setattr(run, "stop", stop)
        with pytest.raises(RuntimeError):
            desk.pm.disable("asker", operator="op")
        desk.do("asker", raw=str(tmp_path / "after.bin"))
        assert wait_for(lambda: desk.pm.counts()["not-allowed"] == 1, BOUND), desk.pm.counts()
        desk.settle()
        assert "after" not in [r.request_id for r in owner.handled]
        assert "after" not in [m.get("request_id") for m in desk.collector.requests()]
    finally:
        if run is not None:
            type(run).stop(run)             # the run's own stop: the child ends, the link closes
            assert not run.is_up()
        desk.close()
