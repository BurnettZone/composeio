"""Characterization of ``compose_plugins._child.main``, the process a subprocess plug-in runs in.

What a caller sees, pinned as it is: exit codes and the words on stderr, what goes onto the
link and in which order, which exception leaves ``main``, ``sys.argv`` and ``sys.path`` as the
plug-in finds them, when the plug-in's code is first imported, and the health reports.

Two ways in. IN-PROCESS: ``main(argv)`` is called here on one end of a socketpair whose other
end already holds every frame, so a return is told from a ``SystemExit``. No thread outlives
its test: a case ends before the health poll starts, or with a ``stop`` frame, or the test
plug-in ends the poll when the test is over.
REAL: a child started the way the runner starts it (plus pipes for stdout and stderr).
"""
from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time

import pytest
from composebus.transport import BusMessage, MessageType

from compose_plugins import _child

OPTIONS = "(the options are ['--fd'])"
START = {"_ctl": "start"}
SIGNAL_SETTLE_S = 0.25         # after ``running``: the child has parked in its read (see test_real_signals_are_not_handled)
STOP = {"_ctl": "stop"}

KIT = '''
    import os, sys, threading, time
    from composebus.plugin import ComposePlugin

    LOG = []
    END = []       # the test is over: a poll that is still running ends on its next report


    def note(*words):
        LOG.append(words)
        print(*words, flush=True)


    note("import", os.path.basename(sys.argv[0]), sys.argv[1:], "composebus.bus" in sys.modules,
         sorted(m for m in sys.modules if m.startswith("compose_plugins")))


    class Ok(ComposePlugin):
        reason = None
        polls_after_raise = 0

        def start(self, bus):
            self._b = bus
            note("start", sys.argv[1:], getattr(self, "ui_port", "unset"),
                 type(getattr(self, "ui_port", None)).__name__, bus.bus_id)
            bus.subscribe_events("plugins/t/in", self._on)
            bus.publish_state("plugins/t/state", "up")

        def _on(self, ns, et, data):
            if et == "reason":
                self.reason = data["to"]
            elif et == "threads":
                note("threads", [(t.name, t.daemon) for t in threading.enumerate()
                                 if t.name.endswith("(poll)")], threading.active_count())
            else:
                self._b.publish_event("plugins/t/out", et, dict(data))
                self._b.publish_event("plugins/t/undeclared", "x", {})
                self._b.publish_event("plugins/t/state", "an event where a STATE is declared", {})

        def health_reason(self):
            if END:
                raise RuntimeError("the test is over")
            if self.reason == "raise":
                self.polls_after_raise += 1
                raise RuntimeError(f"health boom {self.polls_after_raise}")
            return self.reason

        def stop(self):
            note("stop")


    class Config(Ok):
        def start(self, bus):
            note("config", type(self.config).__name__, self.config.model_dump())


    class Raises(ComposePlugin):
        def start(self, bus):
            raise RuntimeError("boom in start")


    class InitRaises(ComposePlugin):
        def __init__(self, config=None):
            raise ValueError("boom in init")


    class Exits(ComposePlugin):
        def start(self, bus):
            sys.exit(7)


    class Hangs(ComposePlugin):
        def start(self, bus):
            note("hanging")
            time.sleep(600)


    class Degraded(ComposePlugin):
        def start(self, bus):
            pass

        def health_reason(self):
            if END:
                raise RuntimeError("the test is over")
            return "sensor offline"


    class EmptyReason(Degraded):
        def health_reason(self):
            return ""


    class ZeroReason(Degraded):
        def health_reason(self):
            return 0


    class ReasonIsNotCallable(Degraded):
        health_reason = "a text, not a method"


    class FirstReportRaises(Degraded):
        def health_reason(self):
            raise RuntimeError("first report boom")


    class StopRaises(Degraded):
        def health_reason(self):
            return None

        def stop(self):
            note("stop raising")
            raise RuntimeError("stop boom")


    class Threaded(Ok):
        def start(self, bus):
            super().start(bus)
            self._go = threading.Event()
            threading.Thread(target=self._late).start()
            threading.Thread(target=time.sleep, args=(600,), daemon=True).start()

        def _late(self):
            self._go.wait(30)
            time.sleep(0.3)
            note("thread done")

        def stop(self):
            note("stop")
            self._go.set()


    class Quiet(ComposePlugin):
        def start(self, bus):
            pass


    class Flood(ComposePlugin):
        def start(self, bus):
            for n in range(3000):
                bus.publish_event("plugins/t/out", "n", {"n": n, "pad": "x" * 200})


    class Prints(ComposePlugin):
        def start(self, bus):
            print("to stdout")
            print("to stderr", file=sys.stderr)


    class NotAPlugin:
        def __init__(self, config=None):
            note("never built")
'''


@pytest.fixture
def plugdir(tmp_path):
    d = tmp_path / "plugs"
    d.mkdir()
    return d


def kit(plugdir, name="kit"):
    (plugdir / f"{name}.py").write_text(textwrap.dedent(KIT))
    return name


def configure(plugdir, entry="kit:Ok", **over):
    cfg = {"_ctl": "configure", "domain": "t", "entry": entry, "sys_path": [str(plugdir)],
           "config": {}, "publishes": [["plugins/t/state", "STATE"], ["plugins/t/out", "EVENT"]],
           "subscribes": [["plugins/t/in", "EVENT"]], "ui_port_arg": None}
    cfg.update(over)
    return cfg


def without(cfg, *keys):
    return {k: v for k, v in cfg.items() if k not in keys}


def event(et="ping", data=None, ns="plugins/t/in", source="host"):
    return BusMessage(namespace=ns, type=MessageType.EVENT, event_type=et, data=data or {},
                      source=source).to_json()


def encode(frames):
    return b"".join(f if isinstance(f, bytes) else (json.dumps(f) + "\n").encode() for f in frames)


def brief(line):
    """A frame from the child without its clock and counters."""
    obj = json.loads(line)
    if "_ctl" in obj:
        return obj
    return {k: obj[k] for k in ("ns", "type", "val", "evt", "data") if k in obj}


STATE_UP = {"ns": "plugins/t/state", "type": MessageType.STATE.value, "val": "up"}
RUNNING = {"_ctl": "health", "state": "running"}


def echo(et="ping", data=None):
    frame = {"ns": "plugins/t/out", "type": MessageType.EVENT.value, "evt": et}
    return dict(frame, data=data) if data else frame          # empty data is left out


# =========================================================================== #
# IN-PROCESS
# =========================================================================== #
class Outcome:
    def __init__(self):
        self.returned = self.exited = self.raised = None
        self.lines: "list[dict]" = []
        self.fd = -1
        self.argv_after: "list[str]" = []


@pytest.fixture
def inproc(monkeypatch, plugdir):
    """Call ``main`` here. Restores ``sys.path`` and ``sys.modules``; fails a test that leaves a
    thread behind (a poll that is still running is told to end, through the kit's END)."""
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "argv", ["prog", "--fd", "0", "left", "alone"])
    modules_before = set(sys.modules)
    threads_before = set(threading.enumerate())
    hosts = []

    def run(frames, words=(), argv_is_none=False, fd_text="{fd}"):
        host, child_end = socket.socketpair()
        hosts.append(host)
        out = Outcome()
        out.fd = child_end.detach()           # main's socket object owns it from here
        host.sendall(encode(frames))
        host.shutdown(socket.SHUT_WR)
        argv = ["--fd", fd_text.format(fd=out.fd), *words]
        if argv_is_none:
            monkeypatch.setattr(sys, "argv", ["prog"] + argv)
        try:
            out.returned = _child.main(None if argv_is_none else argv)
        except SystemExit as exc:
            out.exited = exc
        except Exception as exc:
            out.raised = exc
        out.argv_after = list(sys.argv)
        host.setblocking(False)
        data = b""
        while True:
            try:
                chunk = host.recv(65536)
            except BlockingIOError:
                break
            if not chunk:
                break
            data += chunk
        out.lines = [brief(x) for x in data.splitlines()]
        return out

    yield run
    for host in hosts:
        host.close()
    for name in set(sys.modules) - modules_before:
        if name.startswith("kit"):
            sys.modules[name].END.append(True)
    end = time.time() + 10
    while time.time() < end and any(t.is_alive() for t in set(threading.enumerate()) - threads_before):
        time.sleep(0.02)
    left = [t.name for t in set(threading.enumerate()) - threads_before if t.is_alive()]
    for name in set(sys.modules) - modules_before:
        if name.startswith("kit"):
            del sys.modules[name]
    assert left == [], left


def log_of(name="kit"):
    return [list(x) for x in sys.modules[name].LOG]


# ---- the runner's own words ------------------------------------------------ #
@pytest.mark.parametrize("words, said", [
    ([], "runner option --fd is required"),
    (["--fd"], "runner option --fd needs a value"),
    (["--fd", "x"], "runner option --fd 'x' is not an int"),
    (["--fd", ""], "runner option --fd '' is not an int"),
    (["--fd", "3.0"], "runner option --fd '3.0' is not an int"),
    (["--fd", "--fd"], "runner option --fd '--fd' is not an int"),
    (["--fd", "x", "--fd"], "runner option --fd 'x' is not an int"),
    (["-x"], f"unknown runner option '-x' {OPTIONS}"),
    (["-"], f"unknown runner option '-' {OPTIONS}"),
    (["--bogus", "7", "--fd", "3"], f"unknown runner option '--bogus' {OPTIONS}"),
    (["--FD", "3"], f"unknown runner option '--FD' {OPTIONS}"),
    (["--fd=3"], f"unknown runner option '--fd=3' {OPTIONS}"),
    (["x"], "runner option --fd is required"),
    (["x", "--fd", "3"], "runner option --fd is required"),
    (["", "--fd", "3"], "runner option --fd is required"),
    (["3"], "runner option --fd is required"),
])
def test_the_runners_own_words_are_refused_with_2_and_one_line(words, said, capsys):
    given = list(words)
    assert _child.main(given) == 2
    cap = capsys.readouterr()
    assert cap.err == said + "\n" and cap.out == ""
    assert given == words, "the caller's list is not changed"


def test_the_words_come_from_sys_argv_only_when_argv_is_none(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["prog", "-x"])
    assert _child.main() == 2
    assert capsys.readouterr().err == f"unknown runner option '-x' {OPTIONS}\n"
    assert _child.main(None) == 2
    assert capsys.readouterr().err == f"unknown runner option '-x' {OPTIONS}\n"
    assert _child.main([]) == 2                    # an empty list is still the caller's list
    assert capsys.readouterr().err == "runner option --fd is required\n"
    assert _child.main(()) == 2
    assert capsys.readouterr().err == "runner option --fd is required\n"
    assert _child.main(("--fd",)) == 2             # any sequence of words
    assert capsys.readouterr().err == "runner option --fd needs a value\n"
    assert sys.argv == ["prog", "-x"]


def test_the_table_of_options_and_the_poll_period():
    assert _child.RUNNER_OPTIONS == {"--fd": True}
    assert _child.HEALTH_POLL_S == 0.2


def test_the_table_decides_which_options_are_read_and_which_are_required(monkeypatch, capsys):
    monkeypatch.setitem(_child.RUNNER_OPTIONS, "--opt", False)
    for words, said in [
            (["--fd", "x"], "runner option --fd 'x' is not an int"),      # --opt is not required
            (["--opt", "1"], "runner option --fd is required"),
            (["--opt"], "runner option --opt needs a value"),
            (["--opt", "1", "--fd", "x"], "runner option --fd 'x' is not an int"),
            (["--fd", "x", "--opt"], "runner option --opt needs a value"),
            (["--opt", "1", "--opt", "2"], "runner option --fd is required"),
            (["-x"], "unknown runner option '-x' (the options are ['--fd', '--opt'])")]:
        assert _child.main(words) == 2
        assert capsys.readouterr().err == said + "\n", words
    monkeypatch.setitem(_child.RUNNER_OPTIONS, "--zz", True)
    monkeypatch.setitem(_child.RUNNER_OPTIONS, "--aa", True)
    assert _child.main([]) == 2
    assert capsys.readouterr().err == "runner option --fd is required\n", "the first in the table"
    assert _child.main(["--fd", "x"]) == 2
    assert capsys.readouterr().err == "runner option --zz is required\n"
    assert _child.main(["--aa", "1", "--fd", "x"]) == 2
    assert capsys.readouterr().err == "runner option --zz is required\n"


def test_a_negative_fd_is_an_int_and_the_socket_refuses_it(capsys):
    with pytest.raises(ValueError, match="negative file descriptor"):
        _child.main(["--fd", "-1"])
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("fd_text", ["{fd}", " {fd} ", "+{fd}", "0{fd}", "{fd}\n"])
def test_the_fd_is_read_with_int_and_a_closed_link_is_exit_0(inproc, capsys, fd_text):
    out = inproc([], fd_text=fd_text)
    assert isinstance(out.exited, SystemExit) and out.exited.code == 0
    assert out.returned is None and out.lines == []
    assert capsys.readouterr().err == ""


# ---- the two frames before the plug-in ------------------------------------- #
@pytest.mark.parametrize("first", [START, STOP, {}, {"ns": "plugins/t/in"}, {"_ctl2": "configure"}])
def test_a_first_frame_that_is_not_configure_returns_4(inproc, plugdir, capsys, first):
    out = inproc([first, START])
    assert out.returned == 4 and out.exited is None and out.lines == []
    assert capsys.readouterr().err == "protocol: first frame must be _ctl=configure\n"


@pytest.mark.parametrize("second", [STOP, {}, {"ns": "plugins/t/in"}, {"_ctl": "configure"}])
def test_a_second_frame_that_is_not_start_returns_4_and_imports_nothing(inproc, plugdir, capsys,
                                                                         second):
    kit(plugdir)
    path_before = list(sys.path)
    out = inproc([configure(plugdir), second])
    assert out.returned == 4 and out.exited is None and out.lines == []
    assert capsys.readouterr().err == "protocol: second frame must be _ctl=start\n"
    assert "kit" not in sys.modules and sys.path == path_before


@pytest.mark.parametrize("frames_before", [0, 1, 2])
@pytest.mark.parametrize("ctl, shown", [("health", "'health'"), ("degraded", "'degraded'"),
                                        ("Stop", "'Stop'"), ("", "''"), (None, "None"),
                                        (["stop"], "['stop']"), (0, "0"), (False, "False")])
def test_a_ctl_the_child_does_not_take_is_exit_4_at_every_place(inproc, plugdir, capsys, ctl, shown,
                                                                 frames_before):
    kit(plugdir)
    frames = [configure(plugdir, "kit:Degraded"), START][:frames_before] + [{"_ctl": ctl}, STOP]
    out = inproc(frames)
    assert isinstance(out.exited, SystemExit) and out.exited.code == 4 and out.returned is None
    assert capsys.readouterr().err == f"protocol: _ctl {shown} refused\n"
    assert out.lines == ([{"_ctl": "degraded", "reason": "sensor offline"}] if frames_before == 2
                         else [])


@pytest.mark.parametrize("frames_before", [0, 1])
@pytest.mark.parametrize("raw, kind, text", [
    (b"not json\n", ValueError, "Expecting value"),
    (b"[1, 2]\n", ValueError, "frame is not a JSON object"),
    (b'"configure"\n', ValueError, "frame is not a JSON object"),
    (b"null\n", ValueError, "frame is not a JSON object"),
    (b"\n", ValueError, "Expecting value"),
])
def test_a_line_that_is_not_one_json_object_leaves_main_as_a_valueerror(inproc, plugdir, capsys, raw,
                                                                         kind, text, frames_before):
    out = inproc([configure(plugdir)][:frames_before] + [raw])
    assert type(out.raised) in (kind, json.JSONDecodeError) and text in str(out.raised)
    assert isinstance(out.raised, kind) and out.lines == []
    assert capsys.readouterr().err == ""


def test_the_link_closing_is_exit_0_at_every_place_and_stop_is_not_called(inproc, plugdir, capsys):
    kit(plugdir)
    out = inproc([configure(plugdir)])
    assert isinstance(out.exited, SystemExit) and out.exited.code == 0 and out.lines == []
    assert "kit" not in sys.modules
    assert capsys.readouterr().err == ""


# ---- what configure must hold, and in which order it is read ---------------- #
def test_the_order_in_which_configure_is_read(inproc, plugdir, capsys):
    kit(plugdir)
    full = configure(plugdir, "kit:Degraded")
    path_before = list(sys.path)

    out = inproc([without(full, "sys_path", "publishes", "domain", "entry", "config"), START], ["x"])
    assert type(out.raised) is KeyError and out.raised.args == ("sys_path",)
    assert sys.path == path_before

    out = inproc([without(full, "publishes", "domain", "entry", "config"), START], ["x"])
    assert type(out.raised) is KeyError and out.raised.args == ("publishes",)
    assert sys.path == [str(plugdir)] + path_before, "sys_path is applied before publishes is read"

    out = inproc([without(full, "domain", "entry", "config"), START], ["x"])
    assert out.returned == 2, "the appended words are judged before the domain is read"
    capsys.readouterr()

    out = inproc([dict(without(full, "domain", "entry", "config"), ui_port_arg=["{port}"]), START],
                 ["x"])
    assert out.returned == 3, "the port is recovered before the domain is read"
    capsys.readouterr()

    out = inproc([without(full, "domain", "entry", "config"), START])
    assert type(out.raised) is KeyError and out.raised.args == ("domain",)
    assert "kit" not in sys.modules and capsys.readouterr().err == ""

    out = inproc([without(full, "entry", "config"), START])
    assert out.returned == 3 and out.lines == []
    assert capsys.readouterr().err.splitlines()[-1] == "start raised KeyError: 'entry'"
    assert "kit" not in sys.modules

    out = inproc([without(full, "config"), START])
    assert out.returned == 3 and out.lines == []
    assert capsys.readouterr().err.splitlines()[-1] == "start raised KeyError: 'config'"
    assert "kit" in sys.modules, "the entry is resolved before the config is read"

    out = inproc([without(full, "ui_port_arg", "subscribes"), START, STOP])
    assert out.returned == 0, "a missing template is no ui; subscribes is not read"
    assert out.lines == [{"_ctl": "degraded", "reason": "sensor offline"}]


def test_sys_path_gets_the_entries_in_their_order_at_the_front(inproc, plugdir, capsys):
    kit(plugdir)
    other, third = str(plugdir / "other"), str(plugdir / "third")
    path_before = list(sys.path)
    out = inproc([configure(plugdir, "kit:Degraded", sys_path=[other, str(plugdir), third, other]),
                  START, STOP])
    assert out.returned == 0
    assert sys.path == [other, str(plugdir), third, other] + path_before


@pytest.mark.parametrize("bad, kind", [(None, TypeError), (7, TypeError)])
def test_a_sys_path_or_publishes_that_is_no_list_leaves_main_as_a_typeerror(inproc, plugdir, bad,
                                                                             kind):
    out = inproc([configure(plugdir, sys_path=bad), START])
    assert type(out.raised) is kind
    out = inproc([configure(plugdir, publishes=bad), START])
    assert type(out.raised) is kind


def test_the_plugin_is_built_with_the_config_on_a_private_bus(inproc, plugdir, capsys):
    kit(plugdir)
    out = inproc([configure(plugdir, "kit:Config", domain="some_domain", config={}), START, STOP])
    assert out.returned == 0
    assert log_of()[1:] == [["config", "Config", {}], ["stop"]]
    out = inproc([configure(plugdir, "kit:Ok", domain="some_domain", config=None), START, STOP])
    assert log_of()[-2:] == [["start", ["--fd", "0", "left", "alone"], "unset", "NoneType",
                              "child-some_domain"], ["stop"]]
    out = inproc([configure(plugdir, "kit:Ok", config=7), START, STOP])
    assert out.returned == 3 and out.lines == []
    assert capsys.readouterr().err.splitlines()[-1].startswith("start raised TypeError: ")


# ---- normal life ------------------------------------------------------------ #
def test_normal_life_in_order(inproc, plugdir, capsys):
    kit(plugdir)
    frames = [configure(plugdir), START, event("ping", {"k": 1}),
              {"_ctl": "configure"}, START,                       # again: ignored
              event("back", {}, ns="plugins/t/out", source="anyone"),   # never echoed back
              event("pong", {"k": 2}), STOP, event("late", {})]
    out = inproc(frames)
    assert out.returned == 0 and out.exited is None and out.raised is None
    assert out.lines == [STATE_UP, RUNNING, echo("ping", {"k": 1}), echo("pong", {"k": 2})]
    log = log_of()
    assert log[0][0] == "import" and [x[0] for x in log] == ["import", "start", "stop"]
    assert capsys.readouterr().err == ""


def test_what_is_loaded_when_the_plugins_code_is_first_imported(inproc, plugdir):
    kit(plugdir)
    inproc([configure(plugdir), START, STOP])
    what, _prog, _argv, bus_loaded, _mods = log_of()[0]
    assert what == "import" and bus_loaded is True


def test_a_stop_that_raises_leaves_main_and_the_poll_is_stopped_first(inproc, plugdir,
                                                                                   capsys):
    kit(plugdir)
    out = inproc([configure(plugdir, "kit:StopRaises"), START, STOP])
    assert type(out.raised) is RuntimeError and str(out.raised) == "stop boom"
    assert out.lines == [RUNNING]
    assert log_of()[-1] == ["stop raising"]
    # the fixture fails this test if the poll thread is still alive: stop is set BEFORE
    # the plug-in's stop is called


@pytest.mark.parametrize("entry, last", [
    ("kit:Raises", "start raised RuntimeError: boom in start"),
    ("kit:InitRaises", "start raised ValueError: boom in init"),
    ("kit:Missing", "start raised AttributeError: module 'kit' has no attribute 'Missing'"),
    ("no_such_module_here:P", "start raised ModuleNotFoundError: No module named "
                              "'no_such_module_here'"),
    ("", "start raised ValueError: Empty module name"),
])
def test_a_start_that_raises_returns_3_with_the_reason_last(inproc, plugdir, capsys, entry, last):
    kit(plugdir)
    out = inproc([configure(plugdir, entry), START, STOP])
    assert out.returned == 3 and out.exited is None and out.lines == []
    err = capsys.readouterr().err
    assert err.startswith("Traceback (most recent call last):\n")
    assert err.splitlines()[-1] == last and err.endswith("\n")
    assert err.count("start raised") == 1


def test_an_entry_that_is_no_plugin_class_is_refused_before_it_is_built(inproc, plugdir, capsys):
    kit(plugdir)
    out = inproc([configure(plugdir, "kit:NotAPlugin"), START, STOP])
    assert out.returned == 3 and out.lines == []
    last = capsys.readouterr().err.splitlines()[-1]
    assert last.startswith("start raised BuildRefused: run.entry 'kit:NotAPlugin' resolves to ")
    assert [x[0] for x in log_of()] == ["import"]


def test_a_plugin_that_exits_in_start_leaves_main_as_that_exit(inproc, plugdir, capsys):
    kit(plugdir)
    out = inproc([configure(plugdir, "kit:Exits"), START, STOP])
    assert isinstance(out.exited, SystemExit) and out.exited.code == 7 and out.lines == []
    assert capsys.readouterr().err == ""


# ---- health ------------------------------------------------------------------ #
@pytest.mark.parametrize("entry, first", [
    ("kit:Degraded", {"_ctl": "degraded", "reason": "sensor offline"}),
    ("kit:EmptyReason", {"_ctl": "degraded", "reason": ""}),
    ("kit:ZeroReason", {"_ctl": "degraded", "reason": 0}),
    ("kit:ReasonIsNotCallable", RUNNING),
    ("kit:Quiet", RUNNING),             # no health_reason at all
])
def test_the_first_health_report(inproc, plugdir, entry, first):
    kit(plugdir)
    out = inproc([configure(plugdir, entry), START, STOP])
    assert out.returned == 0 and out.lines == [first]


def test_a_first_report_that_raises_leaves_main(inproc, plugdir, capsys):
    kit(plugdir)
    out = inproc([configure(plugdir, "kit:FirstReportRaises"), START, STOP])
    assert type(out.raised) is RuntimeError and str(out.raised) == "first report boom"
    assert out.lines == [] and capsys.readouterr().err == ""


# ---- the appended words and the ui port ------------------------------------- #
PORT = ["--port", "{port}"]
NOT_RECOVERED = "ui port not recovered: "


@pytest.mark.parametrize("template, words, code, said", [
    (None, ["x"], 2, f"unknown runner option 'x' {OPTIONS}"),
    (None, ["--port", "8080"], 2, f"unknown runner option '--port' {OPTIONS}"),
    (None, ["--fd", "9"], 2, f"duplicate runner option '--fd' {OPTIONS}"),
    (None, ["", "--fd"], 2, f"unknown runner option '' {OPTIONS}"),
    ([], ["x"], 2, f"unknown runner option 'x' {OPTIONS}"),
    ("", ["--fd"], 2, f"duplicate runner option '--fd' {OPTIONS}"),
    (0, ["x"], 2, f"unknown runner option 'x' {OPTIONS}"),
    (False, ["x"], 2, f"unknown runner option 'x' {OPTIONS}"),
    (PORT, ["x", "--port", "8080"], 2,
     f"{NOT_RECOVERED}unknown runner option 'x' before the port tokens {OPTIONS}"),
    (PORT, ["--fd", "9", "--port", "8080"], 2,
     f"{NOT_RECOVERED}duplicate runner option '--fd' before the port tokens {OPTIONS}"),
    (PORT, ["--fd", "--port", "8080"], 2,
     f"{NOT_RECOVERED}duplicate runner option '--fd' before the port tokens {OPTIONS}"),
    # more template than words: the slice counts from the end, so a word is still "extra"
    (PORT + ["x"], ["--port", "8080"], 2,
     f"{NOT_RECOVERED}unknown runner option '--port' before the port tokens {OPTIONS}"),
    (PORT, ["8080"], 3, f"{NOT_RECOVERED}fewer tokens than the template (template "
                        "['--port', '{port}'], tokens ['8080'])"),
    (PORT, [], 3, f"{NOT_RECOVERED}fewer tokens than the template (template "
                  "['--port', '{port}'], tokens [])"),
    ([], [], 3, f"{NOT_RECOVERED}fewer tokens than the template (template [], tokens [])"),
    ("", [], 3, f"{NOT_RECOVERED}fewer tokens than the template (template '', tokens [])"),
    (0, [], 3, f"{NOT_RECOVERED}fewer tokens than the template (template 0, tokens [])"),
    (False, [], 3, f"{NOT_RECOVERED}fewer tokens than the template (template False, tokens [])"),
    (PORT, ["--port", "x"], 3, f"{NOT_RECOVERED}token 'x' does not match '{{port}}' (template "
                               "['--port', '{port}'], tokens ['--port', 'x'])"),
    (PORT, ["--port", "0"], 3, f"{NOT_RECOVERED}port 0 is outside 1 to 65535 (template "
                               "['--port', '{port}'], tokens ['--port', '0'])"),
    (["--port"], ["--port"], 3,
     f"{NOT_RECOVERED}the port text is missing or not the same in every place (template "
     "['--port'], tokens ['--port'])"),
])
def test_appended_words_that_are_refused(inproc, plugdir, capsys, template, words, code, said):
    kit(plugdir)
    argv_before = list(sys.argv)
    out = inproc([configure(plugdir, ui_port_arg=template), START, STOP], words)
    assert out.returned == code and out.exited is None and out.raised is None
    assert capsys.readouterr().err == said + "\n"
    assert out.lines == [] and "kit" not in sys.modules
    assert out.argv_after == argv_before


@pytest.mark.parametrize("template", [7, True])
def test_a_template_with_no_length_leaves_main_as_a_typeerror(inproc, plugdir, template):
    out = inproc([configure(plugdir, ui_port_arg=template), START, STOP], ["x"])
    assert type(out.raised) is TypeError and "kit" not in sys.modules


@pytest.mark.parametrize("template, words, port", [
    (PORT, ["--port", "8080"], 8080),
    (["--listen=127.0.0.1:{port}"], ["--listen=127.0.0.1:65535"], 65535),
    (["--fd", "{port}"], ["--fd", "1"], 1),
    (["-h", "{port}"], ["-h", "9"], 9),
    (["{port}", "{port}"], ["77", "77"], 77),
])
def test_the_port_is_an_int_on_the_instance_before_start(inproc, plugdir, capsys, template, words,
                                                         port):
    kit(plugdir)
    out = inproc([configure(plugdir, ui_port_arg=template), START, STOP], words)
    assert out.returned == 0 and out.lines == [STATE_UP, RUNNING]
    assert log_of()[1] == ["start", ["--fd", "0", "left", "alone"], port, "int", "child-t"]
    assert out.argv_after == ["prog", "--fd", "0", "left", "alone"], \
        "sys.argv is not touched when the caller gave the words"


def test_with_no_ui_the_instance_gets_no_port_and_sys_argv_stays(inproc, plugdir):
    kit(plugdir)
    out = inproc([configure(plugdir), START, STOP], argv_is_none=True)
    assert out.returned == 0
    assert log_of()[0][2] == ["--fd", str(out.fd)]
    assert log_of()[1] == ["start", ["--fd", str(out.fd)], "unset", "NoneType", "child-t"]
    assert out.argv_after == ["prog", "--fd", str(out.fd)]


@pytest.mark.parametrize("template, words", [(PORT, ["--port", "8080"]), (["{port}"], ["8080"]),
                                             (["--fd", "{port}"], ["--fd", "8080"])])
def test_the_port_words_are_gone_from_sys_argv_before_the_plugin_is_imported(inproc, plugdir,
                                                                             template, words):
    kit(plugdir)
    out = inproc([configure(plugdir, ui_port_arg=template), START, STOP], words, argv_is_none=True)
    assert out.returned == 0
    assert log_of()[0][2] == ["--fd", str(out.fd)], "as the plug-in's import saw sys.argv"
    assert log_of()[1] == ["start", ["--fd", str(out.fd)], 8080, "int", "child-t"]
    assert out.argv_after == ["prog", "--fd", str(out.fd)]


def test_a_port_that_is_not_recovered_leaves_sys_argv_alone(inproc, plugdir, capsys):
    out = inproc([configure(plugdir, ui_port_arg=PORT), START, STOP], ["--port", "x"],
                 argv_is_none=True)
    assert out.returned == 3
    assert out.argv_after == ["prog", "--fd", str(out.fd), "--port", "x"]


@pytest.mark.parametrize("template, words, where", [(PORT, ["--port", "8080"], " (ui_port 8080)"),
                                                    (None, [], "")])
def test_a_start_that_raises_names_the_port_when_there_is_one(inproc, plugdir, capsys, template,
                                                              words, where):
    kit(plugdir)
    out = inproc([configure(plugdir, "kit:Raises", ui_port_arg=template), START, STOP], words)
    assert out.returned == 3
    assert capsys.readouterr().err.splitlines()[-1] == \
        f"start raised RuntimeError: boom in start{where}"


# =========================================================================== #
# REAL child processes
# =========================================================================== #
def _default_sigint() -> None:
    """Runs in the child between fork and exec.  Whoever started this run may have SIGINT ignored (a job a script
    starts with ``&``), and an ignored signal stays ignored across exec; Python then installs no KeyboardInterrupt
    handler.  The runner does NOT do this (RISK-PC-RUNNER-SIGINT-INHERITED-IGNORED: runner.py starts the child with
    no preexec_fn); this reset belongs to the test helper only, so the signal tests do not depend on how pytest was
    started."""
    signal.signal(signal.SIGINT, signal.SIG_DFL)


class Child:
    """One real child, started like the runner starts it (plus pipes for stdout, stderr), with one difference: it adds
    a SIGINT reset (``preexec_fn=_default_sigint``) that the runner does not do.  See
    RISK-PC-RUNNER-SIGINT-INHERITED-IGNORED."""

    def __init__(self, words=()):
        self.host, child_end = socket.socketpair()
        self.fd = child_end.fileno()
        os.set_inheritable(self.fd, True)
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "compose_plugins._child", "--fd", str(self.fd), *words],
            pass_fds=(self.fd,), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, close_fds=True, preexec_fn=_default_sigint)
        child_end.close()
        self.host.settimeout(30)
        self.rfile = self.host.makefile("rb")
        self.code = self.out = self.err = None

    def send(self, *frames):
        self.host.sendall(encode(frames))

    def line(self):
        raw = self.rfile.readline()
        return brief(raw) if raw else None          # None: the child closed the link

    def lines(self, count):
        return [self.line() for _ in range(count)]

    def close_link(self):
        self.host.shutdown(socket.SHUT_RDWR)

    def end(self, timeout=30):
        out, err = self.proc.communicate(timeout=timeout)
        self.code, self.out, self.err = self.proc.returncode, out.decode(), err.decode()
        return self.code

    def kill(self):
        if self.proc.poll() is None:
            os.kill(self.proc.pid, signal.SIGKILL)
        self.proc.communicate(timeout=30)
        self.rfile.close()
        self.host.close()


@pytest.fixture
def child(plugdir):
    made = []

    def start(words=()):
        made.append(Child(words))
        return made[-1]

    yield start
    for c in made:
        c.kill()


def test_real_normal_life_and_what_the_plugin_sees(child, plugdir):
    kit(plugdir)
    c = child()
    c.send(configure(plugdir), START)
    assert c.lines(2) == [STATE_UP, RUNNING]
    c.send(event("ping", {"k": 1}), event("threads"), event("pong", {}))
    assert c.lines(2) == [echo("ping", {"k": 1}), echo("pong", {})]
    c.send(STOP)
    assert c.end() == 0 and c.err == ""
    assert c.line() is None, "nothing more came on the link"
    fd = ["--fd", str(c.fd)]
    first, *rest = c.out.splitlines()
    assert first.startswith(f"import _child.py {fd} True ['compose_plugins', ")
    assert "'compose_plugins.derive'" in first and "'compose_plugins.runner'" in first
    for host_side in ("lifecycle", "web", "conformance", "_child"):
        assert f"'compose_plugins.{host_side}'" not in first, first
    assert rest == [f"start {fd} unset NoneType child-t",
                    "threads [('Thread-1 (poll)', True)] 2",
                    "stop"]


def test_real_ui_port_and_sys_argv(child, plugdir):
    kit(plugdir)
    c = child(["--port", "8080"])
    c.send(configure(plugdir, ui_port_arg=PORT), START, STOP)
    assert c.end() == 0 and c.err == ""
    fd = ["--fd", str(c.fd)]
    assert c.out.splitlines()[0].startswith(f"import _child.py {fd} True ")
    assert c.out.splitlines()[1:] == [f"start {fd} 8080 int child-t", "stop"]


def test_real_a_link_that_closes_is_exit_0_without_stop(child, plugdir):
    kit(plugdir)
    c = child()
    c.send(configure(plugdir), START)
    assert c.lines(2) == [STATE_UP, RUNNING]
    c.close_link()
    assert c.end() == 0 and c.err == ""
    assert [x.split()[0] for x in c.out.splitlines()] == ["import", "start"]


@pytest.mark.parametrize("frames, code, last", [
    ([], 0, None),
    ([START], 4, "protocol: first frame must be _ctl=configure"),
    ([{"_ctl": "configure"}, STOP], 4, "protocol: second frame must be _ctl=start"),
    ([{"_ctl": "health"}], 4, "protocol: _ctl 'health' refused"),
    ([b"not json\n"], 1, "json.decoder.JSONDecodeError: Expecting value: line 1 column 1 (char 0)"),
    ([b"[]\n"], 1, "ValueError: frame is not a JSON object"),
    ([{"_ctl": "configure"}, START], 1, "KeyError: 'sys_path'"),
])
def test_real_exit_codes_before_the_plugin(child, frames, code, last):
    c = child()
    c.send(*frames)
    c.host.shutdown(socket.SHUT_WR)
    assert c.end() == code and c.out == ""
    assert (c.err.splitlines() or [None])[-1] == last
    assert c.line() is None


@pytest.mark.parametrize("entry, code, last, said", [
    ("kit:Raises", 3, "start raised RuntimeError: boom in start", []),
    ("kit:Exits", 7, None, []),
    ("kit:FirstReportRaises", 1, "RuntimeError: first report boom", []),
    ("kit:StopRaises", 1, "RuntimeError: stop boom", [RUNNING]),
    ("kit:Prints", 0, "to stderr", [RUNNING]),
])
def test_real_exit_codes_with_a_plugin(child, plugdir, entry, code, last, said):
    kit(plugdir)
    c = child()
    c.send(configure(plugdir, entry), START, STOP)
    assert c.end() == code
    assert (c.err.splitlines() or [None])[-1] == last
    assert [c.line() for _ in said] == said and c.line() is None
    if entry == "kit:Prints":
        assert c.out.splitlines()[1:] == ["to stdout"] and c.err == "to stderr\n"


def test_real_a_bad_bus_frame_after_start_is_exit_1_without_stop(child, plugdir):
    kit(plugdir)
    c = child()
    c.send(configure(plugdir), START, {"ns": "plugins/t/in"}, STOP)
    assert c.end() == 1
    assert c.err.splitlines()[-1] == "KeyError: 'type'"
    assert [x.split()[0] for x in c.out.splitlines()] == ["import", "start"]


def test_real_a_fd_that_is_not_open_is_exit_1():
    cp = subprocess.run([sys.executable, "-m", "compose_plugins._child", "--fd", "999"],
                        capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert cp.returncode == 1 and cp.stdout == ""
    assert cp.stderr.splitlines()[-1].startswith("OSError: [Errno 9]")


def test_real_health_is_reported_on_change_only_and_a_raise_does_not_end_the_poll(child, plugdir):
    kit(plugdir)
    c = child()
    c.send(configure(plugdir), START)
    assert c.lines(2) == [STATE_UP, RUNNING]
    c.send(event("reason", {"to": "sensor offline"}))
    assert c.line() == {"_ctl": "degraded", "reason": "sensor offline"}
    time.sleep(0.7)                       # several polls with the same reason: nothing is sent
    c.send(event("reason", {"to": ""}))
    assert c.line() == {"_ctl": "degraded", "reason": ""}
    c.send(event("reason", {"to": None}))
    assert c.line() == RUNNING
    c.send(event("reason", {"to": "raise"}))
    time.sleep(1.0)                       # every poll raises: the first is logged, the poll goes on
    c.send(event("reason", {"to": "again"}), event("ping", {}))
    assert c.line() == echo("ping", {})
    assert c.line() == {"_ctl": "degraded", "reason": "again"}, "the poll did not outlive the raises"
    time.sleep(0.5)
    c.send(STOP)
    assert c.end() == 0
    assert c.line() is None
    err = c.err.splitlines()
    assert err[0] == "child health poll failed (continuing): RuntimeError('health boom 1')"
    assert "Traceback (most recent call last):" in err
    counts = [int(m.group(1)) for x in err for m in [re.search(r"has failed (\d+) times in a row", x)] if m]
    assert counts and all(n & (n - 1) == 0 for n in counts), counts      # thinned: 2, 4, 8 ...
    assert any("child health poll recovered after" in x for x in err)
    assert c.out.splitlines()[-1] == "stop"


@pytest.mark.parametrize("sig, code, last", [(signal.SIGTERM, -signal.SIGTERM, None),
                                             (signal.SIGINT, -signal.SIGINT, "KeyboardInterrupt")])
def test_real_signals_are_not_handled(child, plugdir, sig, code, last):
    kit(plugdir)
    c = child()
    c.send(configure(plugdir), START)
    assert c.lines(2) == [STATE_UP, RUNNING]
    # ``running`` is sent BEFORE the child starts its health thread and parks in its read.  A SIGINT sent the
    # instant it is read can arrive in that start-up window, where the child may not end at all or may end with
    # exit 1 ([CXC-PC-RUNNER-SIGNALS]).  Measured: 13 of 700 children (quiet machine), 0 of 600 with the signal
    # 1 ms or later, 0 of 250 at 100 ms under load.  So the test lets the child settle, as its neighbours do.
    time.sleep(SIGNAL_SETTLE_S)
    os.kill(c.proc.pid, sig)
    assert c.end() == code
    assert (c.err.splitlines() or [None])[-1] == last
    assert [x.split()[0] for x in c.out.splitlines()] == ["import", "start"]


def test_the_test_helper_resets_an_inherited_ignored_sigint(child, plugdir):
    """Tests the TEST HELPER ``Child``, not the runner.  A job a script starts with ``&`` has SIGINT ignored, and a
    child inherits that across exec: Python then installs no KeyboardInterrupt handler.  The helper resets SIGINT to
    the default, so the signal tests above do not depend on how pytest was started.  The runner has no such reset
    (RISK-PC-RUNNER-SIGINT-INHERITED-IGNORED), so this proves nothing about the product."""
    kit(plugdir)
    before = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        c = child()
    finally:
        signal.signal(signal.SIGINT, before)
    c.send(configure(plugdir), START)
    assert c.lines(2) == [STATE_UP, RUNNING]
    time.sleep(SIGNAL_SETTLE_S)
    os.kill(c.proc.pid, signal.SIGINT)
    assert c.end(timeout=10) == -signal.SIGINT      # the helper's default SIGINT, not a runner behaviour


def test_real_a_plugin_thread_keeps_the_process_until_it_ends(child, plugdir):
    kit(plugdir)
    c = child()
    c.send(configure(plugdir, "kit:Threaded"), START)
    assert c.lines(2) == [STATE_UP, RUNNING]
    c.send(STOP)
    assert c.end() == 0 and c.err == ""
    assert c.out.splitlines()[-2:] == ["stop", "thread done"]


def test_real_a_plugin_that_hangs_in_start_says_nothing_and_is_not_timed_out(child, plugdir):
    kit(plugdir)
    c = child()
    c.send(configure(plugdir, "kit:Hangs"), START, STOP)
    c.host.settimeout(1.5)
    with pytest.raises(TimeoutError):
        c.rfile.readline()
    assert c.proc.poll() is None
    os.kill(c.proc.pid, signal.SIGKILL)
    assert c.end() == -signal.SIGKILL and c.out.splitlines()[-1] == "hanging"


def test_real_floods_both_ways_keep_their_order(child, plugdir):
    kit(plugdir)
    c = child()
    c.send(configure(plugdir, "kit:Flood"), START)
    got = c.lines(3001)
    assert [x["data"]["n"] for x in got[:-1]] == list(range(3000)) and got[-1] == RUNNING
    c.send(STOP)
    assert c.end() == 0 and c.err == ""

    c = child()
    c.send(configure(plugdir), START)
    assert c.lines(2) == [STATE_UP, RUNNING]
    sender = threading.Thread(target=c.send, args=[event("n", {"n": n}) for n in range(1500)])
    sender.start()
    got = c.lines(1500)
    sender.join(30)
    assert [x["data"]["n"] for x in got] == list(range(1500))
    c.send(STOP)
    assert c.end() == 0 and c.err == ""
