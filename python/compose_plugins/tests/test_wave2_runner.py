"""[CXC-PC-SUBPROCESS-RUNNER] and [CXC-PC-RUNNER-LOCAL-ONLY]: the runner over
an inherited AF_UNIX socketpair, newline-delimited JSON frames, crashes become
failed(<reason>), the host survives, the declared-publish boundary."""
from __future__ import annotations

import errno
import gc
import json
import os
import socket
import subprocess
import sys
import textwrap

import pytest
from composebus.bus import ComposeIOBus
from composebus.transport import BusMessage, MessageType

from compose_plugins import runner as R

from wave2_helpers import WRITE_RAW_SRC, wait_for

PLUGINS = {
    "ok_plug": """
        from typing import ClassVar
        from composebus.plugin import ComposePlugin
        class P(ComposePlugin):
            name = "ok"
            def start(self, bus):
                self._bus = bus
                bus.subscribe_events("plugins/t/in", self._on)
                bus.publish_state("plugins/t/state", "up")
            def _on(self, ns, et, data):
                self._bus.publish_event("plugins/t/out", "echo", dict(data))
                self._bus.publish_event("plugins/t/undeclared", "x", {})
            def health_reason(self):
                return None
    """,
    "raise_plug": """
        from composebus.plugin import ComposePlugin
        class P(ComposePlugin):
            def start(self, bus):
                raise RuntimeError("boom in start")
    """,
    "exit_plug": """
        import os
        from composebus.plugin import ComposePlugin
        class P(ComposePlugin):
            def start(self, bus):
                os._exit(1)
    """,
    "degraded_plug": """
        from composebus.plugin import ComposePlugin
        class P(ComposePlugin):
            def start(self, bus):
                pass
            def health_reason(self):
                return "sensor offline"
    """,
    "raw_plug": """
        import json
        from composebus.plugin import ComposePlugin
        from composebus.transport import BusMessage, MessageType
        class P(ComposePlugin):
            def start(self, bus):
                # a hostile child bypasses the child-side filter and writes raw
                frame = BusMessage(namespace="_server/evil", type=MessageType.STATE, value=1).to_json()
                write_raw((json.dumps(frame) + "\\n").encode())
    """,
    "badctl_plug": """
        from composebus.plugin import ComposePlugin
        class P(ComposePlugin):
            def start(self, bus):
                # write an unlisted control frame onto the inherited link
                write_raw(b'{"_ctl": "frobnicate"}\\n')
    """,
}


@pytest.fixture
def plugdir(tmp_path):
    for name, src in PLUGINS.items():
        (tmp_path / f"{name}.py").write_text(WRITE_RAW_SRC + textwrap.dedent(src))
    return tmp_path


def _run(plugdir, module, bus=None, timeout=10.0, **kw):
    statuses = []
    sp = R.SubprocessPlugin(
        domain="t", entry=f"{module}:P", sys_path=[str(plugdir)], config={},
        bus=bus, publishes={("plugins/t/state", "STATE"), ("plugins/t/out", "EVENT")},
        subscribes={("plugins/t/in", "EVENT")}, on_status=statuses.append,
        start_timeout=timeout, **kw)
    sp.start()
    return sp, statuses


def test_socketpair_is_af_unix_and_refuses_otherwise(monkeypatch):
    a, b = R.make_socketpair()
    assert a.family == socket.AF_UNIX == b.family
    a.close()
    b.close()

    class Fake:
        family = socket.AF_INET

        def close(self):
            pass
    monkeypatch.setattr(socket, "socketpair", lambda *x, **k: (Fake(), Fake()))
    with pytest.raises(R.RunnerRefused) as ei:
        R.make_socketpair()
    print(ei.value)
    assert "never falls back to TCP" in str(ei.value)


def test_ctl_vocabulary_is_exactly_the_five():
    assert set(R.CTL_VALUES) == {"configure", "start", "stop", "health", "degraded"}
    with pytest.raises(R.RunnerRefused):
        R.ctl_frame("frobnicate")
    assert json.loads(R.ctl_frame("stop")) == {"_ctl": "stop"}


def test_bus_frame_round_trips_through_busmessage_json():
    msg = BusMessage(namespace="plugins/t/out", type=MessageType.EVENT, event_type="e",
                     data={"n": 1}, source="s")
    line = R.frame_from_message(msg)
    assert line.endswith(b"\n") and line.count(b"\n") == 1
    back = BusMessage.from_json(json.loads(line))
    assert (back.namespace, back.type, back.event_type, back.data) == \
        (msg.namespace, msg.type, msg.event_type, msg.data)


def test_round_trip_through_a_child_and_the_publish_boundary(plugdir):
    bus = ComposeIOBus(bus_id="host")
    got = []
    bus.subscribe_events("plugins/t/out", lambda ns, et, d: got.append(d))
    sp, statuses = _run(plugdir, "ok_plug", bus=bus)
    try:
        assert sp.pid != os.getpid()
        assert wait_for(lambda: bus.get_state("plugins/t/state") == "up")
        bus.publish_event("plugins/t/in", "ping", {"k": 1})
        assert wait_for(lambda: got == [{"k": 1}])
        assert bus.get_namespace("plugins/t/undeclared") is None   # child filtered it
        assert statuses[-1] == "running"
    finally:
        sp.stop()
    assert sp.status == "stopped"


def test_raise_in_start_is_failed_with_the_reason(plugdir):
    sp, statuses = _run(plugdir, "raise_plug")
    assert wait_for(lambda: sp.status.startswith("failed"))
    print(sp.status)
    assert sp.status.startswith("failed(exit code 3") and "boom in start" in sp.status


def test_os_exit_is_failed_with_the_exit_code(plugdir):
    sp, _ = _run(plugdir, "exit_plug")
    assert wait_for(lambda: sp.status.startswith("failed"))
    print(sp.status)
    assert sp.status.startswith("failed(exit code 1")


def test_kill_9_is_failed_naming_the_signal_and_a_sibling_keeps_working(plugdir):
    bus = ComposeIOBus(bus_id="host")
    got = []
    bus.subscribe_events("plugins/t/out", lambda ns, et, d: got.append(d))
    victim, _ = _run(plugdir, "degraded_plug")
    sibling, _ = _run(plugdir, "ok_plug", bus=bus)
    try:
        os.kill(victim.pid, 9)
        assert wait_for(lambda: victim.status.startswith("failed"))
        print(victim.status)
        assert victim.status == "failed(killed by signal SIGKILL)"
        bus.publish_event("plugins/t/in", "ping", {"after": "crash"})
        assert wait_for(lambda: {"after": "crash"} in got)
    finally:
        sibling.stop()


class _ResetAtEnd(socket.socket):
    """Linux's end of a link whose other side closed with bytes unread: ECONNRESET, not an end of file."""

    def recv_into(self, *args):
        n = super().recv_into(*args)
        if n == 0:
            raise ConnectionResetError(errno.ECONNRESET, "Connection reset by peer")
        return n


def _reset_pair():
    host_end, child_end = R.make_socketpair()
    return _ResetAtEnd(fileno=host_end.detach()), child_end


@pytest.mark.parametrize("module, status", [
    ("raise_plug", "failed(exit code 3: start raised RuntimeError: boom in start)"),
    ("exit_plug", "failed(exit code 1)"),
    ("ok_plug", "failed(killed by signal SIGKILL)")])
def test_a_reset_link_is_an_end_of_stream_and_the_childs_exit_is_the_reason(plugdir, module, status):
    sp, _ = _run(plugdir, module, socketpair=_reset_pair)
    if module == "ok_plug":
        assert sp.status == "running"
        os.kill(sp.pid, 9)
    assert wait_for(lambda: sp.status.startswith("failed"))
    assert sp.status == status


def test_a_stop_whose_link_is_reset_is_stopped_not_failed(plugdir):
    sp, statuses = _run(plugdir, "ok_plug", socketpair=_reset_pair)
    sp.stop()
    sp._reader.join(10)
    assert sp.status == "stopped" and not [s for s in statuses if s.startswith("failed")], statuses


def test_degraded_arrives_as_a_ctl_frame(plugdir):
    sp, statuses = _run(plugdir, "degraded_plug")
    try:
        assert wait_for(lambda: sp.status == "degraded(sensor offline)")
    finally:
        sp.stop()


def test_an_unlisted_ctl_from_the_child_is_refused_loudly(plugdir):
    sp, _ = _run(plugdir, "badctl_plug")
    assert wait_for(lambda: sp.status.startswith("failed"))
    print(sp.status)
    assert "protocol: control frame _ctl='frobnicate' refused" in sp.status


def test_child_holds_no_inet_socket_and_host_opens_no_listener(plugdir):
    psutil = pytest.importorskip("psutil")
    me = psutil.Process(os.getpid())
    before = {c.laddr for c in me.net_connections(kind="inet") if c.status == "LISTEN"}
    sp, _ = _run(plugdir, "ok_plug", bus=ComposeIOBus(bus_id="h"))
    try:
        child = psutil.Process(sp.pid)
        assert child.net_connections(kind="inet") == []
        unix = [c for c in child.net_connections(kind="unix")]
        assert unix, "the child should hold the inherited AF_UNIX link"
        after = {c.laddr for c in me.net_connections(kind="inet") if c.status == "LISTEN"}
        assert after == before
    finally:
        sp.stop()


def test_no_start_handshake_is_failed(plugdir, tmp_path):
    (tmp_path / "hang_plug.py").write_text(textwrap.dedent("""
        import time
        from composebus.plugin import ComposePlugin
        class P(ComposePlugin):
            def start(self, bus):
                time.sleep(30)
    """))
    sp, _ = _run(tmp_path, "hang_plug", timeout=1.0)
    print(sp.status)
    assert sp.status == "failed(no start handshake within 1.0s)"


JUNK = WRITE_RAW_SRC + """
from composebus.plugin import ComposePlugin
class P(ComposePlugin):
    def start(self, bus):
        write_raw(b'{"namespace": "x"}\\n')
"""


def test_a_malformed_frame_from_the_child_is_refused_loudly(tmp_path):
    (tmp_path / "junk_plug.py").write_text(JUNK)
    sp, _ = _run(tmp_path, "junk_plug")
    assert wait_for(lambda: sp.status.startswith("failed"))
    print(sp.status)
    assert sp.status.startswith("failed(protocol: bad bus frame")


def test_host_drops_an_undeclared_frame_from_a_hostile_child(plugdir):
    """The host enforces the declared publishes itself, not only the child."""
    bus = ComposeIOBus(bus_id="host")
    sp, _ = _run(plugdir, "raw_plug", bus=bus)
    try:
        assert wait_for(lambda: "_server/evil:STATE" in sp.refused_frames)
        print(sp.refused_frames)
        assert bus.get_state("_server/evil") is None
    finally:
        sp.stop()


def _recording_pair():
    """(the child's link numbers as they are made, a ``socketpair`` that records them)."""
    links = []

    def pair():
        host_end, child_end = R.make_socketpair()
        links.append(child_end.fileno())
        return host_end, child_end
    return links, pair


@pytest.fixture
def busy_host():
    """The host as a long test run leaves it: so many files open that the next one is past
    fd 63. ``pass_fds`` keeps the host's number in the child, so the link is there too."""
    gc.collect()        # a file freed by a later collection would leave a low number open
    held = []
    try:
        while True:
            probe = os.dup(0)
            os.close(probe)
            if probe > 70:
                break
            held.append(os.open(os.devnull, os.O_RDONLY))
        yield
    finally:
        for fd in held:
            os.close(fd)


@pytest.mark.parametrize("module, status", [
    ("badctl_plug", "failed(protocol: control frame _ctl='frobnicate' refused"),
    ("junk_plug", "failed(protocol: bad bus frame")])
def test_a_hostile_child_finds_its_link_past_fd_63(plugdir, busy_host, module, status):
    """The hostile children write onto the link whatever its number: a fixed scan of fds 3
    to 63 found nothing on a busy host, wrote nothing, and the test timed out silently."""
    (plugdir / "junk_plug.py").write_text(JUNK)
    links, pair = _recording_pair()
    sp, _ = _run(plugdir, module, socketpair=pair)
    assert links[0] > 63, links       # else this run proves nothing about a high number
    assert wait_for(lambda: sp.status.startswith("failed"))
    print(sp.status)
    assert sp.status.startswith(status), sp.status


def test_a_hostile_childs_undeclared_frame_is_dropped_past_fd_63(plugdir, busy_host):
    bus = ComposeIOBus(bus_id="host")
    links, pair = _recording_pair()
    sp, _ = _run(plugdir, "raw_plug", bus=bus, socketpair=pair)
    try:
        assert links[0] > 63, links
        assert wait_for(lambda: "_server/evil:STATE" in sp.refused_frames), sp.status
    finally:
        sp.stop()


def test_write_raw_with_no_link_is_a_loud_error():
    run = subprocess.run([sys.executable, "-c", WRITE_RAW_SRC + "\nwrite_raw(b'x')\n"],
                         stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert run.returncode != 0 and "no AF_UNIX link among the open files" in run.stderr, run.stderr
