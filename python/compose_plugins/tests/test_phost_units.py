"""The host side of notices, where the acceptance tests don't look: the consent line of a host
whose notices wake nobody, and the ends of a run that come at a bad moment."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time

import psutil
import pytest

from compose_plugins import runner as R
from compose_plugins.consent import ConsentRecord
from compose_plugins.errors import ConsentRefused
from compose_plugins.host import Host

from phost_helpers import (  # noqa: F401 - bench and desk are fixtures
    BIG, LONG, DeafLink, bench, desk, end, gone, hang, manifest, package, within,
)
from wave2_helpers import wait_for

WAKES = "; a notice can wake an idle agent"
QUIET = 'sends "mail" notices to you and to any agent, in its own words'
INSIDE = " (it runs inside the host, which can't hold it to this)"
MAIL = {"publishes": ["mail"], "subscribes": ["notice/operator/*"]}


# --------------------------------------------------------------------------- #
# PHOST-CONSENT-LINES, line-quiet
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("level", ["subprocess", "inprocess"])
@pytest.mark.parametrize("wakes", [True, False, "no attribute"])
def test_quiet_host(desk, monkeypatch, level, wakes):  # noqa: F811
    d = desk(level=level)
    if wakes == "no attribute":
        monkeypatch.delattr(Host, "notices_wake")
    else:
        d.host.notices_wake = wakes
    d.install(d.source(notices=MAIL))
    wider = d.source(version="1.1.0", notices=dict(MAIL, publishes=["mail", "dsd"]))
    prompts = [d.host.gate_calls[0].content, d.pm.prepare_upgrade(wider).content]
    end = INSIDE if level == "inprocess" else ""
    for shown in prompts:
        values = {ln.grant: ln.value for ln in shown.lines if ln.label == "notices"}
        assert values["notice.publish:mail"] == QUIET + (WAKES if wakes else "") + end
        assert values["notice.subscribe:notice/operator/*"] == \
            "reads the notices meant for you" + end
    assert [ln.grant for ln in prompts[1].lines if ln.added] == ["notice.publish:dsd"]


def test_the_record_of_a_consent_takes_only_whole_grants():
    def record(grant):
        return ConsentRecord("printer", "1.0.0", "0" * 64, (grant,), "op",
                             "2026-12-06T18:40:00Z", "testhost", "granted")
    for grant in ("notice.publish:mail", "notice.subscribe:notice/*", "ui.tab",
                  "ui.home_network"):
        record(grant)
    for grant in ("notice.publish:", "notice.publish:Mail", "notice.publish:notice/*",
                  "notice.subscribe:mail", "notice.read:mail", "notice.", "ui.", "ui.tabs"):
        with pytest.raises(ConsentRefused):
            record(grant)


# --------------------------------------------------------------------------- #
# The ends of a run
# --------------------------------------------------------------------------- #
def writers() -> list:
    return [t for t in threading.enumerate() if t.name == "runner-writer"]


def slow_starter(root, seconds: float) -> dict:
    """The arguments of a plug-in whose ``start`` takes ``seconds``."""
    (root / "slow_start.py").write_text(
        "import time\nfrom composebus.plugin import ComposePlugin\n"
        "class P(ComposePlugin):\n    def start(self, bus):\n"
        f"        open({str(root / 'began')!r}, 'w').close()\n        time.sleep({seconds})\n")
    return dict(domain="slow", entry="slow_start:P", sys_path=[str(root)], config={}, bus=None,
                publishes=set(), subscribes=set(), start_timeout=LONG)


def test_a_stop_during_a_start_ends_both(tmp_path):
    seen = []
    plugin = R.SubprocessPlugin(on_status=seen.append, **slow_starter(tmp_path, 600))
    starter = threading.Thread(target=plugin.start, daemon=True)
    starter.start()
    try:
        assert wait_for((tmp_path / "began").exists, LONG)
        _, took = within(12, plugin.stop)
    finally:
        end(plugin.pid)
    starter.join(3)
    assert not starter.is_alive(), "start still waits for a process that has ended"
    assert plugin.proc.poll() is not None and not writers()
    assert took >= 4.5, "stop gave it no time to end by itself"


def test_a_stop_before_there_is_a_process_leaves_none(tmp_path):
    """The stop comes while ``start`` makes the link."""
    def pair():
        plugin.stop()
        return R.make_socketpair()
    plugin = R.SubprocessPlugin(on_status=lambda s: None, socketpair=pair,
                                **slow_starter(tmp_path, 600))
    try:
        within(12, plugin.start)
        assert plugin.proc.poll() is not None and not writers()
        assert not plugin.status.startswith("running")
    finally:
        end(plugin.pid)


def test_a_config_that_is_no_json_leaves_no_process(tmp_path):
    args = dict(slow_starter(tmp_path, 0), config={"x": object()})
    plugin = R.SubprocessPlugin(on_status=lambda s: None, **args)
    with pytest.raises(TypeError):
        plugin.start()
    assert plugin.proc is None and not writers()


def test_a_process_killed_in_the_middle_of_a_line_is_failed_at_once(bench):  # noqa: F811
    plugin = bench.jammed()
    bench.job(*({"n": n} for n in range(50)))
    began = time.monotonic()
    plugin.proc.kill()
    assert wait_for(lambda: plugin.status.startswith("failed"), LONG)
    assert wait_for(lambda: not writers(), 5), "the writer thread is left"
    assert time.monotonic() - began < 10
    before = plugin.counts()
    bench.job(*({"n": n} for n in range(2000)))      # more than the queue would take
    assert plugin.counts() == before, "a failed plug-in still counts"


def test_the_writer_ends_though_somebody_else_holds_the_link(bench):  # noqa: F811
    """As a process that the plug-in started, and that has a copy of its end, can do."""
    link = DeafLink()
    plugin = bench.start(link=link, config={"out": "x" * BIG}, start_timeout=1)
    assert plugin.status.startswith("failed")
    assert wait_for(lambda: not writers(), 5), "the writer thread is left"


def test_a_status_after_the_failure_does_not_hide_it(tmp_path):
    """A failure in the moment in which the host is told of another status: it hears the
    failure last, and nothing after it."""
    heard = []

    def sink(status):
        if status == "running":
            plugin._fail("link broken: nothing read for 2s")
        heard.append(status)
    plugin = R.SubprocessPlugin(on_status=sink, **slow_starter(tmp_path, 0))
    plugin._set("running")
    plugin._handle_line(b'{"_ctl": "health"}\n')
    assert plugin.status == heard[-1] == "failed(link broken: nothing read for 2s)"


HOST = '''
import json, os, signal, sys, time
from composebus.bus import ComposeIOBus
from compose_plugins.runner import SubprocessPlugin
top, big = sys.argv[1], int(sys.argv[2])
bus = ComposeIOBus(bus_id="host")
p = SubprocessPlugin(domain="printer", entry="printer.plugin:P", sys_path=[top], config={},
                     bus=bus, publishes=set(), subscribes={("plugins/printer/job", "EVENT")},
                     on_status=lambda s: None, start_timeout=60, queue_limit=10)
p.start()
print(p.pid, p.status, flush=True)
os.kill(p.pid, signal.SIGSTOP)
for data in [{"blob": "x" * big}] + [{"n": n} for n in range(50)]:
    bus.publish_event("plugins/printer/job", "e", data)
print("end", flush=True)
'''


def test_a_host_that_ends_does_not_wait_for_a_full_queue(tmp_path):
    top = package(tmp_path, manifest())
    host = subprocess.Popen([sys.executable, "-c", HOST, str(top), str(BIG)],
                            stdout=subprocess.PIPE, text=True)
    child = None
    try:
        pid, status = host.stdout.readline().split()
        assert status == "running"
        # taken while its host lives, so the number is surely the host's child; signalled
        # later only if a process of that number still has the same start time
        child = psutil.Process(int(pid))
        assert child.ppid() == host.pid, "the number isn't the host's child"
        assert host.stdout.readline() == "end\n"
        assert host.wait(10) == 0
        if same(child):
            child.resume()                       # it reads on, finds the end of the link, and ends
        assert wait_for(lambda: gone(child), LONG), "the process outlives its host"
    finally:
        host.kill()
        host.wait()
        if child is not None and same(child):
            child.kill()


def same(proc: psutil.Process) -> bool:
    """Whether the process of that number is still the one taken, by its start time."""
    try:
        return psutil.Process(proc.pid).create_time() == proc.create_time()
    except psutil.NoSuchProcess:
        return False


# --------------------------------------------------------------------------- #
# The locks
# --------------------------------------------------------------------------- #
def test_nobody_waits_while_a_line_is_being_written(bench):  # noqa: F811
    """The lock of the queue is free during a write that stands still."""
    plugin = bench.jammed()
    for _ in range(20):
        assert plugin._writer._ready.acquire(timeout=1), "the lock is held during a write"
        plugin._writer._ready.release()
        time.sleep(0.02)
    assert plugin.status == "running"


def test_a_log_handler_that_publishes_does_not_hold_the_host(bench):  # noqa: F811
    """A host can put its log on the bus, where the same hung plug-in may read it."""
    import logging
    plugin = bench.jammed(queue_limit=1)
    seen = []

    class OnTheBus(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())
            bench.bus.publish_event("plugins/printer/job", "log", {"line": seen[-1]}, "test")
    handler = OnTheBus()
    R.logger.addHandler(handler)
    try:
        bench.job({"n": 0}, {"n": 1})
    finally:
        R.logger.removeHandler(handler)
    assert len(seen) == 1 and plugin.counts()["events_dropped"] == 2


def test_a_hung_plugin_is_told_nothing_twice(bench):  # noqa: F811
    """The frames on the link keep their form: ``configure`` first, then ``start``."""
    got = []

    class Tapped:
        def __call__(self):
            host_end, child_end = R.make_socketpair()
            self._host = host_end
            return _Tap(got, fileno=host_end.detach()), child_end

        def close(self):
            pass
    plugin = bench.running(link=Tapped(), notice_publishes=["mail"])
    first, second = b"".join(got).splitlines()[:2]
    assert json.loads(second) == {"_ctl": "start"}
    frame = json.loads(first)
    assert frame.pop("given") == {}
    assert set(frame) == {"_ctl", "domain", "entry", "sys_path", "config", "publishes",
                          "subscribes", "ui_port_arg"}
    assert plugin.status == "running"


class _Tap(R.socket.socket):
    def __init__(self, got, **kw):
        super().__init__(**kw)
        self._got = got

    def send(self, data, *args):
        n = super().send(data, *args)
        self._got.append(bytes(data[:n]))
        return n
