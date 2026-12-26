"""Fixtures for the media-lane tests, spec 108 [SPEC:BUS-MEDIA-LANE].

THE REAL BROKER. A throwaway mosquitto on 127.0.0.1, one per test, on its own port, stopped by
its own pid (as `test_mqtt_no_local_real.py` does). Its log is written to a file with every log
type on, so a test can read the BROKER's own account of what happened: which clients connected
under which ids, which filters each subscribed, and each PUBLISH's QoS and retain flag. A broker
that cannot be started is a skip with a reason; a broker that starts and misbehaves is a failure.

Topics used: `_media/test/...` for frames and names under `mltest/` for bus state.
"""
from __future__ import annotations

import os

os.environ["COMPOSEIO_OVERLAY_ENV"] = "none"

import itertools
import re
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

GOLDEN = Path(__file__).parent / "golden"
#: The lanes' configured media_bytes_per_s in these tests (required, no default): 2 MB/s, above
#: the full test stream (983040 B/s), so no test frame is shed unless a test says so.
MEDIA_RATE = 2_000_000.0
RELAY_PATH = Path(__file__).resolve().parents[3] / "compose_projects" / "media_relay" / "relay.py"


def load_relay():
    """The relay module, loaded BY FILE PATH (it lives outside the python package, in
    compose_projects/), as test_carousel_kiosk.py loads the kiosk: no sys.path change."""
    import importlib.util
    import sys
    name = "_mltest_media_relay"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, RELAY_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


#: The send buffer a test pins on a publishing lane socket, so the path's buffering is the
#: test's and not the OS's. A loopback socket's send buffer autotunes: on macOS to about 0.5 MB
#: during a stall, on Linux toward net.ipv4.tcp_wmem's maximum (4 MB on Ubuntu 24.04). There a
#: 1.9 MB frame goes into the kernel at once, so it is written to the socket and nothing waits
#: in paho (CI run 51873651820). Linux doubles a requested SO_SNDBUF; both readings are accepted.
PINNED_SNDBUF = 65536


def pin_send_buffer(lane_client, size: int = PINNED_SNDBUF) -> int:
    """Pin SO_SNDBUF on ``lane_client``'s connected paho socket and return the size the OS
    reports. Fails, rather than going on, if there is no socket or the OS kept a larger buffer:
    a test built on an unpinned buffer would again measure the OS's defaults. The pin lasts
    for this socket only; a reconnect opens a new one with the OS default."""
    sock = lane_client.client.socket()
    assert sock is not None, "the lane connection has no socket to pin"
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, size)
    got = sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
    assert got <= 2 * size, f"SO_SNDBUF {size} asked, the OS kept {got}"
    return got


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Broker:
    """One running mosquitto and its log."""

    def __init__(self, port: int, log: Path, proc):
        self.port = port
        self.log = log
        self.proc = proc

    def log_text(self) -> str:
        try:
            return self.log.read_text(errors="replace")
        except FileNotFoundError:
            return ""

    def clients(self) -> list:
        """Client ids the broker saw connect, in order."""
        return re.findall(r"New client connected from \S+ as (\S+) \(", self.log_text())

    def subscriptions(self, client_id: str) -> list:
        """Topic filters `client_id` subscribed, from the broker's subscribe log lines."""
        pat = re.compile(rf"^\d+: {re.escape(client_id)} \d+ (\S+)$", re.M)
        return pat.findall(self.log_text())

    def publishes(self, client_id: str) -> list:
        """(qos, retain, topic, bytes) of each PUBLISH the broker received from `client_id`."""
        pat = re.compile(rf"Received PUBLISH from {re.escape(client_id)} "
                         r"\(d\d, q(\d), r(\d), m\d+, '([^']*)', \.\.\. \((\d+) bytes\)\)")
        return [(int(q), int(r), t, int(n)) for q, r, t, n in pat.findall(self.log_text())]


@pytest.fixture
def media_broker(tmp_path):
    """-> start(extra="") -> Broker, ``extra`` being more lines of mosquitto configuration
    (for example ``max_packet_size 1000000``). Skips (with its reason) when mosquitto is not on
    PATH."""
    exe = shutil.which("mosquitto")
    if exe is None:
        pytest.skip("no `mosquitto` on PATH: the real-broker rows of spec 108 were NOT run")
    procs = []

    def start(extra: str = "") -> Broker:
        port = _free_port()
        log = tmp_path / f"mosquitto-{port}.log"
        conf = tmp_path / f"mosquitto-{port}.conf"
        conf.write_text(f"listener {port} 127.0.0.1\nallow_anonymous true\n"
                        f"persistence false\nmax_queued_messages 0\n"
                        f"log_dest file {log}\nlog_type all\nconnection_messages true\n"
                        f"{extra}")
        proc = subprocess.Popen([exe, "-c", str(conf)], stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        procs.append(proc)
        end = time.time() + 10
        while time.time() < end:
            if proc.poll() is not None:
                pytest.skip("mosquitto refused the test configuration: the row was NOT run")
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                return Broker(port, log, proc)
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("mosquitto did not come up")

    yield start
    for proc in procs:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(10)


class RawWatcher:
    """A raw MQTT 5 client on the broker, OUTSIDE every library under test: it records
    (topic, payload, qos, retain) of what the broker delivered to it."""

    def __init__(self, port: int, topic_filter: str, client_id: str = "mltest-watcher"):
        import paho.mqtt.client as mqtt
        from composeio.paho_compat import new_paho_client
        self.msgs = []
        self._lock = threading.Lock()
        self.c = new_paho_client(mqtt=mqtt, client_id=client_id, protocol=mqtt.MQTTv5)
        self.subscribed = threading.Event()
        self.c.on_subscribe = lambda *a, **k: self.subscribed.set()
        self.c.on_connect = lambda c, u, f, rc, p=None: c.subscribe(topic_filter, qos=0)
        self.c.on_message = self._on_message
        self.c.connect("127.0.0.1", port)
        self.c.loop_start()
        assert self.subscribed.wait(5), "the watcher never subscribed"

    def _on_message(self, c, u, m):
        with self._lock:
            self.msgs.append((m.topic, bytes(m.payload), m.qos, int(m.retain), time.monotonic()))

    def snapshot(self) -> list:
        with self._lock:
            return list(self.msgs)

    def close(self):
        self.c.loop_stop()
        self.c.disconnect()


def wait_until(pred, timeout: float = 10.0, step: float = 0.02) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


class HeldWhileWritten:
    """A watch on the one rule by which the MQTT lane may hold a frame back
    (REQ-MEDIA-LANE-LINK-DROP): a variant is 'not ready' only while paho has not yet written
    the last frame handed to it. It wraps ``lane._ready`` and, on each call, reads paho's own
    flag for that frame BEFORE the lane answers. A frame paho has written stays written, and a
    newer one is handed to paho only under the lane's lock (which every caller of ``_ready`` in
    the lane holds; a test that asks itself is then its only sender), so 'written' then 'not
    ready' is the lane's error, never a race. ``wrong``
    lists each such answer as (variant, seconds since the watch began).

    It also wraps ``lane.publish_media``: an offer made while paho has written the frame
    before it must make the lane send a frame, this one or the one it held (``published`` or
    ``send_failed`` grows); ``stuck`` lists each offer that sent nothing. That catches a holder
    that never lets its frame go, which ``_ready`` alone does not see. Only for a lane whose
    budget is above the stream's rate, as in every test that uses it, so the window never
    holds a frame. The counts are read before paho's flag, so a frame the lane's own timer
    sends in between is counted, never blamed.

    This is a liveness floor with no rate in it: a lane that holds frames on any other ground
    (a timer, a count, a holder that never sends) is caught on any machine, fast or slow,
    while a lane that holds a frame because the network has not written the one before is
    never blamed for it.

    NOT VACUOUS. "No wrong hold" means something only if the watch saw paho write frames, so
    ``check()`` also needs the watch to have read paho's flag set on at least half of the
    frames the lane published while it watched (and on one at least). The flow implies nearly
    all of them: each published frame is asked about again at the next offer, or by the
    lane's timer while a newer frame is held, and the watch reads the flag first. It misses
    the last frame of each variant (never asked about again), a frame a link drop forgot,
    and a frame whose flag paho set between the watch's read and the lane's (a thread
    switch). Half leaves room for those on any machine and still fails a watch that sees
    nothing, or sees few. ``written_seen`` is the count: distinct frames, each kept, so that
    no id is reused.

    WHAT IT CANNOT SEE. The frame it reads is the one the lane RECORDS as waiting
    (``unsent``): it checks the lane against the lane's own record, not against paho. A lane
    that records the wrong object (one marked written later than paho's frame, or never)
    holds frames while this watch sees a frame not yet written, and blames the network. Two
    tests judge that case against paho itself: blackbox/test_real.py::
    test_two_connections_qos_retain_and_control_clean (it keeps what paho's ``publish()``
    returned and needs the lane to send once that is written) and the age test
    (test_media_ids_health_and_input.py::
    test_on_a_link_slower_than_the_budget_frame_age_stays_bounded), which fails there on the
    link's rate ("the Throttle carried ... while the lane kept it fed"): a message that blames
    the machine, because this watch said the lane kept the link fed. Nor does it see a hold
    under the budget window (see above), or a call the lane makes to a ``_ready`` it took
    before the watch was put on (``check()`` then fails on no call)."""

    def __init__(self, lane):
        self.lane, self._orig = lane, lane._ready
        self._orig_publish = lane.publish_media
        self.calls, self.wrong, self.stuck, self._t0 = 0, [], [], time.monotonic()
        self._seen_lock, self._seen = threading.Lock(), {}    # id -> paho's info, seen written
        self._published0 = lane.counters()["published"]
        lane._ready = self._ready
        lane.publish_media = self._publish_media

    @property
    def written_seen(self) -> int:
        """Frames the watch saw paho's flag set on: each counted once."""
        with self._seen_lock:
            return len(self._seen)

    def _written(self, lane_name: str, variant: str) -> bool:
        from composebus.media import media_topic
        with self.lane._clients_lock:
            lc = self.lane._clients.get((lane_name, "pub"))
        if lc is None:
            return True
        with lc.lock:
            info = lc.unsent.get(media_topic(lane_name, variant)) if lc.connected else None
        if info is None:
            return True
        try:
            done = bool(info.is_published())
        except (RuntimeError, ValueError):          # the publish failed: nothing waits
            return True
        if done:
            with self._seen_lock:
                self._seen[id(info)] = info
        return done

    def _ready(self, lane_name, variant) -> bool:
        written = self._written(lane_name, variant)
        ready = self._orig(lane_name, variant)
        self.calls += 1
        if written and not ready:
            self.wrong.append((variant, round(time.monotonic() - self._t0, 3)))
        return ready

    def _sent(self) -> int:
        c = self.lane.counters()
        return c["published"] + c["send_failed"]

    def _publish_media(self, lane_name, variant, *args, **kwargs):
        before = self._sent()                        # first: then paho's flag
        written = self._written(lane_name, variant)
        sent = self._orig_publish(lane_name, variant, *args, **kwargs)
        if written and self._sent() == before:
            self.stuck.append((variant, round(time.monotonic() - self._t0, 3)))
        return sent

    def close(self) -> None:
        """Take the watch off the lane."""
        for name in ("_ready", "publish_media"):
            self.lane.__dict__.pop(name, None)

    def check_holds(self) -> None:
        """The lane held no frame on a ground but an unwritten one, so far. For a check in the
        middle of a flow, before the watch can have seen a frame written; ``check()`` is the
        verdict."""
        assert not self.wrong, (
            f"the lane held a frame back although paho had written the one before it, "
            f"{len(self.wrong)} times (first {self.wrong[:3]}): the lane, not the network, "
            f"is the slow part")
        assert not self.stuck, (
            f"the lane was offered a frame while paho had written the one before it and sent "
            f"nothing, {len(self.stuck)} times (first {self.stuck[:3]}): the lane, not the "
            f"network, is the slow part")

    def check(self) -> None:
        assert self.calls > 0, "the watch saw no call: the lane never asked whether it may send"
        published = self.lane.counters()["published"] - self._published0
        floor = max(1, published // 2)
        assert self.written_seen >= floor, (
            f"the watch saw paho write {self.written_seen} of the {published} frames the lane "
            f"published while it watched (it needs {floor}): a watch that sees no frame "
            f"written can blame no hold, so its silence proves nothing")
        self.check_holds()


def assert_rising_and_distinct(frames) -> None:
    """``frames``: (sequence, codec bytes) of every frame that arrived, in arrival order. Each
    sequence is above the one before, and no frame's bytes arrived twice: a lane that sends a
    frame again, under its old sequence or a new one, fails here."""
    seqs = [s for s, _ in frames]
    back = [(a, b) for a, b in itertools.pairwise(seqs) if b <= a]
    assert not back, f"the sequence did not strictly rise {len(back)} times (first {back[:3]})"
    seen, again = set(), 0
    for _, data in frames:
        again += data in seen
        seen.add(data)
    assert again == 0, f"{again} frames arrived whose bytes had already arrived"


class App:
    """A ComposeIO app on the real broker: a bus over a real MQTTTransport."""

    def __init__(self, port: int, client_id: str):
        from composeio.bus import ComposeIOBus
        from composeio.transport_mqtt import MQTTTransport
        self.t = MQTTTransport(broker="127.0.0.1", port=port, client_id=client_id)
        self.bus = ComposeIOBus(bus_id=client_id, global_transport=self.t)
        self.bus.start(announce_time=False)
        assert wait_until(lambda: self.t.is_connected, 10), "the control transport never connected"

    def stop(self):
        try:
            self.bus.stop()
        finally:
            self.t.stop()
