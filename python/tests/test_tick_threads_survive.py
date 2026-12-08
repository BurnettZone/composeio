"""A tick thread survives ONE exception in its tick, and a failing source says so on the bus.

[CXC-SOB-TICK-SURVIVES] / [CXC-SOB-TICK-HEALTH] (corpora/platform-specs/64-console-sources-on-the-bus.lts).

WHY (survey 2026-12-04, synthesis 1 item 1, [ran 7d]): one OSError in storage_monitor's tick ended
its thread; the process stayed up and the last good value was served with no sign. The same unguarded
loop stood in time_service, the print server's heartbeat, deliverable_watcher._cycle and
fleet_roster's tick. This test drives EVERY tick loop of that family through one parametrized case,
so a loop (or a future one) that drops the guard fails by name. Each case makes its tick raise on
the SECOND call only and asserts the loop kept ticking afterwards.
"""
from __future__ import annotations

import sys
import threading
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT / "services", ROOT / "compose_projects" / "intelligence" / "publisher",
           ROOT / "compose_projects" / "intelligence" / "tools",
           ROOT / "compose_projects" / "fleet-hud"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from composeio import source_bus  # noqa: E402
from composeio.bus import ComposeIOBus  # noqa: E402

PERIOD = 0.02


class Flaky:
    """Counts calls; raises OSError on call number `bad` only."""

    def __init__(self, bad: int = 2):
        self.n = 0
        self.bad = bad

    def hit(self) -> None:
        self.n += 1
        if self.n == self.bad:
            raise OSError(5, "injected: one failed measurement")


def _wait_for(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def _drive_storage_monitor(flaky):
    from storage_monitor.service import StorageMonitor

    def measure(_p):
        flaky.hit()
        return 1000 + flaky.n

    svc = StorageMonitor(path="/", interval_s=PERIOD, measure=measure)
    svc.attach(ComposeIOBus())
    svc.start()
    return svc.stop


def _drive_time_service(flaky):
    from time_service.profile import TimeProfile
    from time_service.service import TimeService

    svc = TimeService(TimeProfile(tick_hz=1.0 / PERIOD),
                      clock=lambda: (flaky.hit(), time.time())[1])
    svc.attach(ComposeIOBus())
    svc.start()
    return svc.stop


def _drive_print_heartbeat(flaky):
    from print_services.server import PrintServices

    stop = threading.Event()
    fake = types.SimpleNamespace(
        _stop=stop, heartbeat_s=PERIOD, bus=types.SimpleNamespace(connected=True),
        _publish_all_registry=flaky.hit, _publish_all_status=lambda: None)
    threading.Thread(target=lambda: PrintServices.heartbeat_loop(fake), daemon=True).start()
    return stop.set


def _drive_deliverable_watcher(flaky, monkeypatch, tmp_path):
    import deliverable_watcher as dw

    real_load = dw.Ledger.load
    monkeypatch.setattr(dw.Ledger, "load",
                        classmethod(lambda cls, p: (flaky.hit(), real_load(p))[1]))
    stop = threading.Event()
    threading.Thread(
        target=lambda: dw.run(str(tmp_path / "ledger.json"), "mqtt://x:1", PERIOD,
                              emit=lambda *a: None, persist=lambda *a: None, stop=stop),
        daemon=True).start()
    return stop.set


def _drive_fleet_roster(flaky, monkeypatch, tmp_path):
    import fleet_roster as fr

    real = fr.RosterComputation.roster
    monkeypatch.setattr(fr.RosterComputation, "roster",
                        lambda self: (flaky.hit(), real(self))[1])
    stop = threading.Event()
    threading.Thread(
        target=lambda: fr.run("mqtt://x:1", bus=ComposeIOBus(), stop=stop, publish_s=PERIOD),
        daemon=True).start()
    return stop.set


def _drive_park(flaky, monkeypatch, tmp_path):
    stop = threading.Event()
    threading.Thread(target=lambda: source_bus.park(stop, poll_s=PERIOD, on_tick=flaky.hit),
                     daemon=True).start()
    return stop.set


def _drive_harness_monitor(flaky):
    import importlib.util

    path = ROOT / "compose_projects" / "intelligence" / "launcher" / "monitor.py"
    spec = importlib.util.spec_from_file_location("harness_monitor_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    mon = mod.HarnessMonitor(read_context=lambda: None, publish_in=lambda **_k: None, poll_s=PERIOD)
    mon.tick = flaky.hit
    mon.start_thread()
    return mon.stop


def _drive_critical_pump(flaky):
    from composeio.peer.critical import CriticalAckOrigin

    origin = CriticalAckOrigin(ComposeIOBus(), tick_ms=int(PERIOD * 1000))
    origin.pump = flaky.hit
    origin._ensure_thread()
    return origin.close


def _drive_print_plugin_heartbeat(flaky):
    from print_services.plugin import PrintServicesPlugin

    stop = threading.Event()
    fake = types.SimpleNamespace(
        _hb_stop=stop, _bus=ComposeIOBus(), _publish_aggregate_registry=lambda: None,
        _service=types.SimpleNamespace(
            heartbeat_s=PERIOD, _publish_all_registry=flaky.hit, _publish_all_status=lambda: None))
    threading.Thread(target=lambda: PrintServicesPlugin._heartbeat_loop(fake), daemon=True).start()
    return stop.set


def _drive_can_bridge_status(flaky, monkeypatch, tmp_path):
    from can_mqtt_bridge import bridge

    monkeypatch.setattr(bridge, "STATUS_PERIOD_S", PERIOD)
    stop = threading.Event()
    fake = types.SimpleNamespace(_status_stop=stop, publish_status=flaky.hit)
    threading.Thread(target=lambda: bridge.CANMQTTBridge._status_loop(fake), daemon=True).start()
    return stop.set


def _drive_fleet_hud_feed(flaky, monkeypatch, tmp_path):
    import fleet_hud

    monkeypatch.setattr(fleet_hud, "poll", lambda: (flaky.hit(), {"soak": 1})[1])
    stop = threading.Event()
    threading.Thread(target=lambda: fleet_hud.feed(ComposeIOBus(), PERIOD, stop), daemon=True).start()
    return stop.set


def _drive_inprocess_health_poll(flaky, monkeypatch, tmp_path):
    # compose_plugins is its own distribution and may be INSTALLED in site-packages: take the
    # copy in THIS tree, whatever is installed, and put the old modules back afterwards.
    def _is_cp(m):
        return m == "compose_plugins" or m.startswith("compose_plugins.")

    saved = {m: sys.modules[m] for m in list(sys.modules) if _is_cp(m)}
    for mod in saved:
        del sys.modules[mod]
    monkeypatch.syspath_prepend(str(ROOT / "python" / "compose_plugins"))
    from compose_plugins.runner import InprocessPlugin
    assert Path(sys.modules["compose_plugins.runner"].__file__).is_relative_to(ROOT)

    calls = {"n": 0}

    class Plugin:
        def __init__(self, config=None):
            pass

        def start(self, _bus):
            pass

        def stop(self):
            pass

        def health_reason(self):      # a different reason every poll: every poll calls on_status
            calls["n"] += 1
            return f"r{calls['n']}"

    host = InprocessPlugin(Plugin, {}, None, lambda _status: flaky.hit(), poll_s=PERIOD)
    host.start()

    def _stop_and_restore():
        host.stop()
        for m in [m for m in sys.modules if _is_cp(m)]:
            del sys.modules[m]
        sys.modules.update(saved)

    return _stop_and_restore


def _drive_session_heartbeat(flaky, monkeypatch, tmp_path):
    """The Composer MCP session heartbeat: an asyncio TASK, so park does not run it. Its loop runs
    on an event loop in a thread; the heartbeat publish raises on call 2 (`flaky`), and the sleep
    between beats is shortened to PERIOD."""
    import asyncio

    # services/ holds a folder called composer_mcp that is not the package: take the package in
    # THIS tree (services/composer_mcp/composer_mcp), and put the modules back afterwards.
    saved = {m: sys.modules[m] for m in list(sys.modules)
             if m == "composer_mcp" or m.startswith("composer_mcp.")}
    for mod in saved:
        del sys.modules[mod]
    monkeypatch.syspath_prepend(str(ROOT / "services" / "composer_mcp"))
    from composer_mcp import intelligence

    assert Path(intelligence.__file__).is_relative_to(ROOT)
    real_sleep = asyncio.sleep

    async def fast_sleep(_s):
        await real_sleep(PERIOD)

    monkeypatch.setattr(intelligence.asyncio, "sleep", fast_sleep)
    bus = ComposeIOBus()
    real_publish_event = bus.publish_event

    def publish_event(namespace, *args, **kwargs):
        if namespace == "composer/intelligence/heartbeat":
            flaky.hit()
        return real_publish_event(namespace, *args, **kwargs)

    monkeypatch.setattr(bus, "publish_event", publish_event)
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    session = intelligence.IntelligenceSession(bus)
    asyncio.run_coroutine_threadsafe(session.ensure_joined(), loop).result(5)

    def _stop():
        asyncio.run_coroutine_threadsafe(session.leave(), loop).result(5)
        loop.call_soon_threadsafe(loop.stop)
        for m in [m for m in sys.modules if m == "composer_mcp" or m.startswith("composer_mcp.")]:
            del sys.modules[m]
        sys.modules.update(saved)

    return _stop


def _tree_compose_plugins(monkeypatch):
    """Take compose_plugins from THIS tree (it may also be installed); returns the restorer."""
    def _is_cp(m):
        return m == "compose_plugins" or m.startswith("compose_plugins.")

    saved = {m: sys.modules[m] for m in list(sys.modules) if _is_cp(m)}
    for mod in saved:
        del sys.modules[mod]
    monkeypatch.syspath_prepend(str(ROOT / "python" / "compose_plugins"))

    def _restore():
        for m in [m for m in sys.modules if _is_cp(m)]:
            del sys.modules[m]
        sys.modules.update(saved)

    return _restore


def _drive_child_health_poll(flaky, monkeypatch, tmp_path):
    """The health poll of a plug-in CHILD process: ``health_reason`` raises on call 2."""
    restore = _tree_compose_plugins(monkeypatch)
    from compose_plugins import _child

    assert Path(_child.__file__).is_relative_to(ROOT)
    monkeypatch.setattr(_child, "HEALTH_POLL_S", PERIOD)

    class Plugin:
        def __init__(self):
            self.n = 0

        def health_reason(self):      # a different reason every poll: every poll sends
            self.n += 1
            flaky.hit()
            return f"r{self.n}"

    stop = _child._report_health(Plugin(), lambda _frame: None)

    def _stop():
        stop.set()
        restore()

    return _stop


def _drive_bus_clock(flaky):
    """The shared clock thread: the loop's own work (``_next_due``) raises on call 2."""
    from composebus.bus_clock import BusClock

    clock = BusClock()
    clock.attach(lambda _now: None, interval=PERIOD)
    real = clock._next_due
    clock._next_due = lambda: (flaky.hit(), real())[1]
    clock.start()
    return clock.stop


class _FastTime:
    """``time`` as the service hub sees it, with a 2 s sleep made PERIOD long."""

    def __getattr__(self, name):
        return getattr(time, name)

    @staticmethod
    def sleep(_s):
        time.sleep(PERIOD)


def _drive_service_hub_supervise(flaky, monkeypatch, tmp_path):
    """The hub's supervision tick (main thread in ``main()``): one workload's ``supervise`` raises."""
    from service_hub import hub

    monkeypatch.setattr(hub, "time", _FastTime())
    fake = types.SimpleNamespace(
        _running=True,
        _snapshot_workloads=lambda: [("w", types.SimpleNamespace(supervise=flaky.hit))],
        _snapshot_apps=lambda: [])
    threading.Thread(target=lambda: hub.ServiceHub.supervise_loop(fake), daemon=True).start()
    return lambda: setattr(fake, "_running", False)


def _drive_kiosk_supervisor(flaky, monkeypatch, tmp_path):
    """The kiosk's self-heal poll: ``runner.alive()`` raises on call 2 (and answers dead otherwise)."""
    sys.path.insert(0, str(ROOT / "compose_projects" / "carousel"))
    import kiosk

    stop = threading.Event()
    fake = types.SimpleNamespace(
        _stop=stop, _log=lambda _m: None, boot=lambda: "booted",
        wire_bus=lambda: ComposeIOBus(),
        runner=types.SimpleNamespace(current="scene.yaml", alive=flaky.hit,
                                     show=lambda *_a, **_k: "shown", stop=lambda: None))
    threading.Thread(
        target=lambda: kiosk.KioskSupervisor.run(fake, autostart=False, poll_s=PERIOD),
        daemon=True).start()
    return stop.set


def _drive_nfc_poller(flaky):
    """The NFC poll loop: the reader raises something other than PN532Error on call 2."""
    from composeio.peripherals.nfc.poller import NfcPoller

    reader = types.SimpleNamespace(read_passive_target_uid=lambda: (flaky.hit(), None)[1])
    sink = types.SimpleNamespace(publish_state=lambda *_a, **_k: None)
    poller = NfcPoller(reader, sink)
    t = threading.Thread(target=lambda: poller.run(interval=PERIOD, iterations=8), daemon=True)
    t.start()
    return lambda: t.join(3.0)


def _drive_peer_link_session(flaky, monkeypatch, tmp_path):
    """The peer link's reconnect loop: building the session object raises on its 2nd attempt, a
    kind of failure the loop's own OSError handler (the connect) does not cover."""
    from composeio.peer import link as link_mod

    class Conn:
        def __init__(self, *_a, **_k):
            flaky.hit()

        def start(self):
            pass

        def send(self, _fr):
            return True

        def close(self):
            pass

    monkeypatch.setattr(link_mod, "socket", types.SimpleNamespace(
        create_connection=lambda *_a, **_k: object()))
    monkeypatch.setattr(link_mod, "F", types.SimpleNamespace(**{**vars(link_mod.F), "MuxConn": Conn}))
    link = link_mod.PeerLink("127.0.0.1", 1, [], backoff_initial=0.005, backoff_max=0.01,
                             jitter=0.0, connect_timeout=0.01)
    link.start()
    return link.stop


def _drive_transcript_idle(flaky, monkeypatch, tmp_path):
    """The transcript publisher's idle hook (the quiet-transcript tick of ``follow_lines``): the avatar
    re-classification raises on call 2. The hook also raises ``_Stopped`` to stop the loop, which the
    guard must not swallow (the stop is asserted by the thread ending)."""
    import tail_follow
    import transcript_publisher as tp

    real_follow = tail_follow.follow_lines
    monkeypatch.setattr(tail_follow, "follow_lines",
                        lambda fh, poll_s=0.5, on_idle=None: real_follow(fh, poll_s=PERIOD, on_idle=on_idle))
    monkeypatch.setattr(tp, "AVATAR_POLL_S", 0.0)
    monkeypatch.setattr(tp.TranscriptPublisher, "avatar_event", lambda _self, _now: (flaky.hit(), None)[1])
    jsonl = tmp_path / "session.jsonl"
    jsonl.write_text("")
    stop = threading.Event()
    t = threading.Thread(
        target=lambda: tp.run(str(jsonl), f"idle-guard-{id(flaky)}", "mqtt://127.0.0.1:1",
                              bus=ComposeIOBus(), stop=stop), daemon=True)
    t.start()

    def _stop():
        stop.set()
        t.join(3.0)
        assert not t.is_alive(), "the stop Event did not end run(): the guard swallowed _Stopped"

    return _stop


def _drive_config_watch(flaky, monkeypatch, tmp_path):
    """The UART bridge's config watch loop: the ACK deadline check raises on call 2."""
    from uart_mqtt_bridge.config_server import ConfigServer

    srv = ConfigServer(lambda _m: None, lambda _d: b"x", [], pace_ms=0, poll_sec=PERIOD,
                       ack_check_sec=PERIOD)
    monkeypatch.setattr(srv, "check_timeouts", flaky.hit)
    stop = threading.Event()
    t = threading.Thread(target=srv.run_watch, args=(stop,), daemon=True)
    t.start()
    return lambda: (stop.set(), t.join(3.0))


def _drive_headless_run(flaky):
    """The render runtime's production daemon (``HeadlessRuntime.run``): the loop's own work
    (``_drain_ctl``, inside ``advance_to``) raises on call 2."""
    from composeio.render.engine.headless import HeadlessRuntime

    rt = HeadlessRuntime()
    rt._started = True                 # no load, no broker: an empty roster, the loop still runs
    real = rt._drain_ctl
    rt._drain_ctl = lambda: (flaky.hit(), real())[1]
    t = threading.Thread(target=rt.run, daemon=True)
    t.start()

    def _stop():
        rt._running = False
        t.join(3.0)
        assert not t.is_alive(), "HeadlessRuntime.run did not end after _running was cleared"

    return _stop


def _drive_transcript_busy(flaky, monkeypatch, tmp_path):
    """The BUSY path of the transcript publisher: lines keep arriving, so ``_idle`` never runs; the
    avatar re-classification that follows each line raises on call 2 (call 1 is the start-up
    baseline). The idle path never calls it here (``AVATAR_POLL_S`` is huge)."""
    import json
    import tail_follow
    import transcript_publisher as tp

    real_follow = tail_follow.follow_lines
    monkeypatch.setattr(tail_follow, "follow_lines",
                        lambda fh, poll_s=0.5, on_idle=None: real_follow(fh, poll_s=PERIOD, on_idle=on_idle))
    monkeypatch.setattr(tp, "AVATAR_POLL_S", 1e9)
    monkeypatch.setattr(tp.TranscriptPublisher, "avatar_event", lambda _self, _now: (flaky.hit(), None)[1])
    jsonl = tmp_path / "busy.jsonl"
    jsonl.write_text("")
    stop = threading.Event()
    t = threading.Thread(
        target=lambda: tp.run(str(jsonl), f"busy-guard-{id(flaky)}", "mqtt://127.0.0.1:1",
                              bus=ComposeIOBus(), stop=stop), daemon=True)
    t.start()
    line = json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n"

    def _feed():
        with open(jsonl, "a", encoding="utf-8") as f:
            while not stop.is_set():
                f.write(line)
                f.flush()
                time.sleep(PERIOD)

    feeder = threading.Thread(target=_feed, daemon=True)
    feeder.start()

    def _stop():
        stop.set()
        feeder.join(3.0)
        t.join(3.0)

    return _stop


def _start_deliverable_monitor(monkeypatch, tmp_path, name):
    """Run ``deliverable_monitor.run`` on a thread with a fast poll, no singleton lock and an in-process
    bus. Returns (thread, transcript path, stop Event, errors list, module)."""
    import singleton
    import tail_follow
    import deliverable_monitor as dm

    monkeypatch.setattr(singleton, "acquire_singleton", lambda *a, **k: object())
    real_follow = tail_follow.follow_lines
    monkeypatch.setattr(tail_follow, "follow_lines",
                        lambda fh, poll_s=0.5, on_idle=None: real_follow(fh, poll_s=PERIOD, on_idle=on_idle))
    jsonl = tmp_path / f"{name}.jsonl"
    jsonl.write_text("")
    stop = threading.Event()
    errors: list = []

    def go():
        try:
            dm.run(str(jsonl), str(tmp_path / f"{name}-ledger.json"), str(tmp_path),
                   "mqtt://127.0.0.1:1", None, PERIOD, bus=ComposeIOBus(), stop=stop)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=go, daemon=True)
    t.start()
    time.sleep(0.3)                    # past the seek-to-end, so the lines below are NEW lines
    return t, jsonl, stop, errors, dm


def _feed_lines(jsonl, stop, line):
    def _feed():
        with open(jsonl, "a", encoding="utf-8") as f:
            while not stop.is_set():
                f.write(line)
                f.flush()
                time.sleep(PERIOD)

    feeder = threading.Thread(target=_feed, daemon=True)
    feeder.start()
    return feeder


def _drive_deliverable_monitor(flaky, monkeypatch, tmp_path):
    """``deliverable_monitor.run``: lines keep arriving and the per-line work (``qualifying_writes``)
    raises on call 2. One bad line must not end the source: it publishes ``deliverable/*`` to the bus."""
    import json

    t, jsonl, stop, errors, dm = _start_deliverable_monitor(monkeypatch, tmp_path, "dm-case")
    monkeypatch.setattr(dm, "qualifying_writes", lambda _entry: (flaky.hit(), [])[1])
    feeder = _feed_lines(jsonl, stop, json.dumps({"type": "assistant", "message": {"content": []}}) + "\n")

    def _stop():
        stop.set()
        feeder.join(3.0)
        t.join(3.0)
        assert not errors, f"deliverable_monitor.run raised: {errors!r}"

    return _stop


def test_deliverable_monitor_survives_a_malformed_transcript_line(monkeypatch, tmp_path):
    """The real malformed shape (``message`` is a string): ``qualifying_writes`` raises
    AttributeError on it. The monitor must read the next line."""
    import json

    t, jsonl, stop, errors, _dm = _start_deliverable_monitor(monkeypatch, tmp_path, "dm-bad")
    try:
        with open(jsonl, "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "assistant", "message": "x"}) + "\n")
        time.sleep(0.5)
        assert t.is_alive(), f"one malformed line ended deliverable_monitor.run: {errors!r}"
    finally:
        stop.set()
        t.join(3.0)


def test_a_transcript_publisher_first_tick_that_raises_does_not_end_run(monkeypatch, tmp_path):
    """The start-up avatar baseline is the FIRST tick: one failure there is logged and the publisher still
    runs ([CXC-SOB-TICK-SURVIVES])."""
    flaky = Flaky(bad=1)
    stopper = _drive_transcript_busy(flaky, monkeypatch, tmp_path)
    try:
        assert _wait_for(lambda: flaky.n >= 4), (
            f"run() ended after a failed first tick (calls so far: {flaky.n})")
    finally:
        stopper()


class _FakeTk:
    """The part of Tk that re-arms a chain: ``after(ms, fn)`` queues ``fn``, one thread runs the queue
    (each callback ``PERIOD`` after the last) and, as Tk does, reports an exception and carries on with
    whatever was queued. A chain whose callback raised before re-arming has nothing queued: it is dead."""

    def __init__(self):
        import queue
        self.q = queue.Queue()
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def after(self, _ms, fn):
        self.q.put(fn)

    def start(self):
        self.thread.start()
        return self.stop

    def _run(self):
        import queue
        while not self.stopped.is_set():
            try:
                fn = self.q.get(timeout=0.05)
            except queue.Empty:
                continue
            time.sleep(PERIOD)
            try:
                fn()
            except Exception:  # noqa: BLE001 — what Tk's report_callback_exception does
                pass

    def stop(self):
        self.stopped.set()
        self.thread.join(3.0)


class _Widget:
    """Any customtkinter widget, for a test that has no display: every method answers another widget."""

    def __init__(self, *_a, **_k):
        pass

    def __getattr__(self, _name):
        return lambda *_a, **_k: _Widget()


def _import_with_stub_ctk(monkeypatch, module):
    """Import a Tk window module of this repository with ``customtkinter`` stubbed (the test needs no
    display and no installed toolkit)."""
    import importlib

    stub = types.ModuleType("customtkinter")
    stub.__getattr__ = lambda name: type(name, (_Widget,), {})
    monkeypatch.setitem(sys.modules, "customtkinter", stub)
    monkeypatch.syspath_prepend(str(ROOT))
    for m in [m for m in sys.modules if m == module or m.startswith(module.split(".")[0] + ".")]:
        monkeypatch.delitem(sys.modules, m)
    return importlib.import_module(module)


def _drive_admin_namespace_refresh(flaky, monkeypatch, tmp_path):
    """The admin console's namespace table (a 5 s Tk ``after`` chain): the row formatting, which is not
    inside the table's own try, raises on call 2 (one bad row)."""
    admin_app = _import_with_stub_ctk(monkeypatch, "admin.admin_app")
    tk = _FakeTk()

    class Row(dict):
        def get(self, key, default=None):
            flaky.hit()
            return super().get(key, default)

    class Tab(admin_app.NamespaceInspectorTab):
        after = lambda self, ms, fn: tk.after(ms, fn)       # noqa: E731

    client = types.SimpleNamespace(list_namespaces=lambda: [Row(name="a/b", engine="json")])
    try:
        Tab(None, client)
    except Exception:  # noqa: BLE001 — the first draw raising is the defect under test, not a crash here
        pass
    return tk.start()


def _drive_admin_services_refresh(flaky, monkeypatch, tmp_path):
    """The admin console's services monitor (a 5 s Tk ``after`` chain): writing the text box, which is
    outside the sections' own try blocks, raises on call 2."""
    import socket

    admin_app = _import_with_stub_ctk(monkeypatch, "admin.admin_app")
    tk = _FakeTk()

    class _Sock:
        def settimeout(self, _s):
            pass

        def connect_ex(self, _addr):
            return 0

        def close(self):
            pass

    monkeypatch.setattr(socket, "socket", lambda *_a, **_k: _Sock())

    class Tab(admin_app.ServicesMonitorTab):
        after = lambda self, ms, fn: tk.after(ms, fn)       # noqa: E731

    client = types.SimpleNamespace(status=lambda: {}, list_namespaces=lambda: [], list_workloads=lambda: [])
    try:
        tab = Tab(None, client)
    except Exception:  # noqa: BLE001
        tab = None
    if tab is not None:
        tab.text = types.SimpleNamespace(configure=lambda **_k: flaky.hit(), delete=lambda *_a: None,
                                         insert=lambda *_a: None)
    return tk.start()


def _drive_simulator_charge_tick(flaky, monkeypatch, tmp_path):
    """The simulator's capacitor timer (a 200 ms Tk ``after`` chain that PUBLISHES to the bus): the
    publish raises on call 2."""
    app = _import_with_stub_ctk(monkeypatch, "simulator.app")
    tk = _FakeTk()

    class Sim(app.SimulatorApp):
        after = lambda self, ms, fn: tk.after(ms, fn)       # noqa: E731

    sim = Sim.__new__(Sim)
    sim._charging = True
    sim._charge_value = 0.0
    sim.bus = types.SimpleNamespace(publish_state=lambda *_a, **_k: flaky.hit(),
                                    publish_event=lambda *_a, **_k: None)
    sim._charge_tick()
    return tk.start()


CASES = {
    "storage_monitor": _drive_storage_monitor,
    "time_service": _drive_time_service,
    "print_services.heartbeat_loop": _drive_print_heartbeat,
    "deliverable_watcher._cycle": _drive_deliverable_watcher,
    "fleet_roster.run": _drive_fleet_roster,
    "source_bus.park(on_tick=)": _drive_park,
    "launcher.monitor.HarnessMonitor.run_forever": _drive_harness_monitor,
    "peer.critical.CriticalAckOrigin pump loop": _drive_critical_pump,
    "print_services.plugin heartbeat": _drive_print_plugin_heartbeat,
    "can_mqtt_bridge._status_loop": _drive_can_bridge_status,
    "fleet_hud.feed": _drive_fleet_hud_feed,
    "compose_plugins.runner in-process health poll": _drive_inprocess_health_poll,
    "composer_mcp.IntelligenceSession._heartbeat_loop": _drive_session_heartbeat,
    "composebus.BusClock._run": _drive_bus_clock,
    "compose_plugins._child health poll": _drive_child_health_poll,
    "service_hub.ServiceHub.supervise_loop": _drive_service_hub_supervise,
    "carousel.kiosk.KioskSupervisor.run": _drive_kiosk_supervisor,
    "peripherals.nfc.NfcPoller.run": _drive_nfc_poller,
    "peer.link.PeerLink._run": _drive_peer_link_session,
    "transcript_publisher.run idle hook": _drive_transcript_idle,
    "uart_mqtt_bridge.ConfigServer.run_watch": _drive_config_watch,
    "render.headless.HeadlessRuntime.run": _drive_headless_run,
    "transcript_publisher.run busy path": _drive_transcript_busy,
    "deliverable_monitor.run per-line work": _drive_deliverable_monitor,
    "admin.NamespaceInspectorTab._refresh_tick": _drive_admin_namespace_refresh,
    "admin.ServicesMonitorTab._refresh_tick": _drive_admin_services_refresh,
    "simulator.SimulatorApp._charge_tick": _drive_simulator_charge_tick,
}


@pytest.mark.parametrize("name", list(CASES))
def test_a_tick_that_raises_once_does_not_end_the_loop(name, monkeypatch, tmp_path, capsys):
    fn = CASES[name]
    flaky = Flaky(bad=2)
    stopper = fn(flaky, monkeypatch, tmp_path) if fn.__code__.co_argcount == 3 else fn(flaky)
    try:
        # call 1 is the start-up/first tick, call 2 raises; calls 3, 4, 5 prove the loop lived.
        assert _wait_for(lambda: flaky.n >= 5), (
            f"{name}: the loop stopped ticking after the exception (calls so far: {flaky.n})")
    finally:
        stopper()


@pytest.mark.parametrize("which", ["poll_once", "check_timeouts"])
def test_the_config_watch_failures_are_caught_by_the_guard_not_by_a_copy(which, monkeypatch, caplog):
    """No source repeats the guard as its own try/except: a failure in either half of the config
    watch loop is reported by the ONE guard (logger ``composeio.source_bus``), and the loop goes on.
    A hand-copied try/except also survives, so the loop reaching a fifth call is not enough; the
    guard's own record is the proof that the guard is what holds the loop."""
    import logging
    from uart_mqtt_bridge.config_server import ConfigServer

    flaky = Flaky(bad=2)
    srv = ConfigServer(lambda _m: None, lambda _d: b"x", [], pace_ms=0, poll_sec=PERIOD,
                       ack_check_sec=PERIOD)
    monkeypatch.setattr(srv, which, flaky.hit)
    stop = threading.Event()
    t = threading.Thread(target=srv.run_watch, args=(stop,), daemon=True)
    with caplog.at_level(logging.ERROR):
        t.start()
        try:
            assert _wait_for(lambda: flaky.n >= 5), f"the watch loop stopped ({flaky.n} calls)"
        finally:
            stop.set()
            t.join(3.0)
    guard = [r for r in caplog.records if r.name == "composeio.source_bus" and "tick failed" in r.getMessage()]
    assert guard, f"the failure was not reported by the guard: {[(r.name, r.getMessage()) for r in caplog.records]}"


# --------------------------------------------------------------------------- #
# [CXC-SOB-TICK-HEALTH]: what a failing or dead source says, as STATE
# --------------------------------------------------------------------------- #
def test_a_failing_then_recovering_source_says_so_as_state():
    bus = ComposeIOBus()
    ns = source_bus.health_ns("probe")
    seen = []
    source_bus.declare(bus, ns, source="probe")
    bus.subscribe(ns, lambda _n, new, _old: seen.append(new))
    flaky = Flaky(bad=2)
    stop = threading.Event()
    t = threading.Thread(target=lambda: source_bus.park(
        stop, poll_s=PERIOD, on_tick=flaky.hit, name="probe", bus=bus), daemon=True)
    t.start()
    assert _wait_for(lambda: flaky.n >= 4)
    stop.set()
    t.join(2.0)
    assert not t.is_alive()
    states = [v["state"] for v in seen]
    assert states == ["failing", "ok", "stopped"], states
    assert seen[0] == {"state": "failing", "error": "OSError", "failures": 1}


@pytest.mark.parametrize("exc", [KeyboardInterrupt, SystemExit])
def test_a_baseexception_is_not_swallowed_by_the_guard(exc):
    """The guard catches Exception only. A BaseException must END the loop (KeyboardInterrupt by
    park's own handler, SystemExit by propagating). Run in a thread with a join timeout, so a
    guard that swallowed it fails by an assertion and does not hang the suite."""
    ticks = []

    def boom():
        ticks.append(1)
        raise exc

    outcome = []

    def target():
        try:
            source_bus.park(threading.Event(), poll_s=PERIOD, on_tick=boom)
            outcome.append("returned")
        except BaseException as e:  # noqa: BLE001
            outcome.append(type(e).__name__)

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(3.0)
    assert not t.is_alive(), f"{exc.__name__} was swallowed: the loop went on ({len(ticks)} ticks)"
    assert len(ticks) == 1
    assert outcome == (["returned"] if exc is KeyboardInterrupt else ["SystemExit"]), outcome


@pytest.mark.parametrize("drive", [_drive_storage_monitor, _drive_time_service])
def test_a_first_tick_that_raises_does_not_stop_the_service_starting(drive):
    """start() ran the first tick unguarded: one OSError there raised out of start() and the
    service never started. The first tick goes through the same guard as the rest."""
    flaky = Flaky(bad=1)
    stopper = drive(flaky)          # start() must not raise
    try:
        assert _wait_for(lambda: flaky.n >= 4), (
            f"the service did not tick after a failed first tick (calls so far: {flaky.n})")
    finally:
        stopper()


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.mark.parametrize("which", ["storage_monitor", "time_service"])
def test_a_periodic_sensor_declares_its_cadence_so_a_dead_one_reads_stale(which):
    """A source that ends (a hang, a BaseException, a kill) cannot publish anything. The only
    thing that can tell its consumers is the cadence it DECLARED: after 3 intervals the
    namespace is STALE, not 'undeclared' for ever."""
    clock = FakeClock()
    bus = ComposeIOBus(clock=clock)
    if which == "storage_monitor":
        from storage_monitor import topics
        from storage_monitor.service import StorageMonitor
        svc = StorageMonitor(path="/", interval_s=30.0, measure=lambda _p: 7)
        ns, iv = topics.FREE_BYTES, 30.0
    else:
        from time_service import topics
        from time_service.profile import TimeProfile
        from time_service.service import TimeService
        svc = TimeService(TimeProfile(tick_hz=1.0))
        ns, iv = topics.BASE, 1.0
    svc.attach(bus)
    svc.tick()
    status = bus.freshness_report()["namespaces"].get(ns)
    assert status and status["cadence"] == "periodic" and status["verdict"] == "fresh", status
    clock.t += 3 * iv + 1.0   # the source is dead: nothing more is published
    assert bus.freshness_report()["namespaces"][ns]["verdict"] == "stale"


# --------------------------------------------------------------------------- #
# The three park users that had no guard: decisions_curator.renew, config_persister.reseed,
# console_supervisor._beat. Each now reaches park with its name and bus, so it is guarded
# AND says "failing"/"ok"/"stopped" as state ([CXC-SOB-TICK-SURVIVES], [CXC-SOB-TICK-HEALTH]).
# --------------------------------------------------------------------------- #
def _call_decisions_curator(bus, stop, tmp_path):
    import decisions_curator as m
    return m.run("mqtt://x:1", "c", str(tmp_path), bus=bus, stop=stop)


def _call_config_persister(bus, stop, tmp_path):
    import config_persister as m
    meta = tmp_path / "meta.json"
    meta.write_text("{}")
    return m.run(str(meta), "mqtt://x:1", "iid", 0.01, bus=bus, stop=stop)


def _call_console_supervisor(bus, stop, tmp_path):
    sys.path.insert(0, str(ROOT / "compose_projects" / "intelligence" / "console"))
    import console_supervisor as m
    return m.run("t", "scene.yaml", str(tmp_path), "mqtt://x:1", [], False, 0.01,
                 bus=bus, stop=stop)


@pytest.mark.parametrize("call,src", [
    (_call_decisions_curator, "decisions-curator"),
    (_call_config_persister, "config_persister"),
    (_call_console_supervisor, "console-supervisor-t"),
])
def test_the_formerly_unguarded_park_users_pass_name_and_bus(call, src, monkeypatch, tmp_path):
    import singleton
    monkeypatch.setattr(singleton, "acquire_singleton", lambda *a, **k: object())
    seen = {}
    real_park = source_bus.park

    def spy(stop=None, **kw):
        seen.update(kw)
        return real_park(stop, **{**kw, "poll_s": 0.01})

    monkeypatch.setattr(source_bus, "park", spy)
    bus = ComposeIOBus()
    stop = threading.Event()
    stop.set()
    call(bus, stop, tmp_path)
    assert seen.get("name") == src and seen.get("bus") is bus, seen
    assert seen.get("on_tick") is not None


# --------------------------------------------------------------------------- #
# The two loops that kept a COPIED try/except now reach the shared guard ([CXC-SOB-TICK-SURVIVES]):
# the print plug-in's heartbeat and the CAN bridge's status loop. Surviving one exception is not
# enough for them (the copy already did that, with a traceback per failing beat): they must go
# THROUGH park, which thins the log and, with a bus, says failing/ok/stopped.
# --------------------------------------------------------------------------- #
def _spy_park(monkeypatch):
    seen = {}
    real_park = source_bus.park

    def spy(stop=None, **kw):
        seen.update(kw)
        return real_park(stop, **kw)

    monkeypatch.setattr(source_bus, "park", spy)
    return seen


def test_the_print_plugin_heartbeat_goes_through_park_with_name_and_bus(monkeypatch):
    from print_services.plugin import PrintServicesPlugin

    seen = _spy_park(monkeypatch)
    bus = ComposeIOBus()
    stop = threading.Event()
    stop.set()          # already stopped: a loop that is not on park returns at once (red, no hang)
    fake = types.SimpleNamespace(
        _hb_stop=stop, _bus=bus, _publish_aggregate_registry=lambda: None,
        _service=types.SimpleNamespace(heartbeat_s=PERIOD, _publish_all_registry=lambda: None,
                                       _publish_all_status=lambda: None))
    PrintServicesPlugin._heartbeat_loop(fake)
    assert seen.get("name") == "print_services_plugin" and seen.get("bus") is bus, seen
    assert seen.get("on_tick") is not None


def test_the_can_bridge_status_loop_goes_through_park(monkeypatch):
    from can_mqtt_bridge import bridge

    seen = _spy_park(monkeypatch)
    stop = threading.Event()
    stop.set()
    fake = types.SimpleNamespace(_status_stop=stop, publish_status=lambda: 0)
    bridge.CANMQTTBridge._status_loop(fake)
    assert seen.get("name") == "can_mqtt_bridge" and seen.get("on_tick") is not None, seen


def test_the_print_server_heartbeat_passes_its_bus(monkeypatch):
    from print_services.server import PrintServices

    seen = _spy_park(monkeypatch)
    bus = types.SimpleNamespace(connected=False)
    stop = threading.Event()
    stop.set()
    fake = types.SimpleNamespace(_stop=stop, heartbeat_s=PERIOD, bus=bus,
                                 _publish_all_registry=lambda: None,
                                 _publish_all_status=lambda: None)
    PrintServices.heartbeat_loop(fake)
    assert seen.get("name") == "print_services" and seen.get("bus") is bus, seen


# --------------------------------------------------------------------------- #
# Park users that kept a COPIED try/except around their own tick: the exception never reached the
# guard, so the source never said "failing". One source per KIND of copy, made to fail, must say so:
#   inline  - a `_tick` nested in run()           (meta_publisher)
#   helper  - a module-level helper `_poll_tick`  (daemon_watch)
#   helper  - a module-level helper `_publish_tick` (away_watch_publisher)
#   bounded - the `_loops` branch, no park at all (project_validator)
# ([CXC-SOB-TICK-SURVIVES], [CXC-SOB-TICK-HEALTH])
# --------------------------------------------------------------------------- #
def _boom(*_a, **_k):
    raise OSError(5, "injected: a failing tick")


def _kind_inline(mp, tp, bus, stop):
    import meta_publisher as m
    return m.SRC, lambda: m.run(str(tp / "no-such-meta.json"), "mqtt://x:1", PERIOD,
                                bus=bus, stop=stop)


def _kind_helper_poll(mp, tp, bus, stop):
    import daemon_watch as m
    mp.setattr(m, "build_liveness_map", _boom)
    return m.SRC, lambda: m.run("mqtt://x:1", ident="t", interval=PERIOD, threshold=60.0,
                                graph_path=str(tp / "g"), file_registry=False,
                                lock_dir=str(tp), bus=bus, stop=stop)


def _kind_helper_publish(mp, tp, bus, stop):
    import away_watch_publisher as m
    mp.setattr(m, "build_payload", _boom)
    mp.setattr(m, "_acquire_lock", lambda: object())
    return m.SRC, lambda: m.run("mqtt://x:1", PERIOD, False, bus=bus, stop=stop)


def _kind_bounded(mp, tp, bus, stop):
    import project_validator as m
    mp.setattr(m, "validate", _boom)
    return m.SRC, lambda: m.run(str(tp / "registry.lts"), tp, "mqtt://x:1", PERIOD, 3,
                                bus=bus, stop=stop)


@pytest.mark.parametrize("kind", [_kind_inline, _kind_helper_poll, _kind_helper_publish,
                                  _kind_bounded], ids=lambda f: f.__name__)
def test_a_park_user_whose_tick_fails_publishes_failing(kind, monkeypatch, tmp_path):
    import singleton
    monkeypatch.setattr(singleton, "acquire_singleton", lambda *a, **k: object())
    bus = ComposeIOBus()
    stop = threading.Event()
    src, call = kind(monkeypatch, tmp_path, bus, stop)
    seen = []
    ns = source_bus.health_ns(src)
    source_bus.declare(bus, ns, source=src)
    bus.subscribe(ns, lambda _n, new, _old: seen.append(new))
    t = threading.Thread(target=call, daemon=True)
    t.start()
    try:
        assert _wait_for(lambda: any(v.get("state") == "failing" for v in seen)), (
            f"{src}: a failing tick published no 'failing' health (seen: {seen})")
        assert seen[0]["error"] == ("FileNotFoundError" if kind is _kind_inline else "OSError")
    finally:
        stop.set()
        t.join(3.0)
    assert not t.is_alive()


# --------------------------------------------------------------------------- #
# P3: a singleton lock is held only while its file object lives. `run()` keeps the reference in
# a local; a refactor that drops it releases the singleton with no test going red. While `run`
# parks, a second acquire of the same name must fail.
# --------------------------------------------------------------------------- #
def _hold_away_watch(mp, tp, bus, stop):
    import away_watch_publisher as m
    return "away-watch-publisher", lambda: m.run("mqtt://x:1", PERIOD, False, bus=bus, stop=stop)


def _hold_deliverable_watcher(mp, tp, bus, stop):
    import deliverable_watcher as m
    return m.LABEL, lambda: m.run(str(tp / "ledger.json"), "mqtt://x:1", PERIOD, bus=bus, stop=stop)


@pytest.mark.parametrize("hold", [_hold_away_watch, _hold_deliverable_watcher],
                         ids=lambda f: f.__name__)
def test_run_keeps_its_singleton_while_it_parks(hold, monkeypatch, tmp_path):
    import singleton
    monkeypatch.setenv("COMPOSEIO_LOCK_DIR", str(tmp_path))
    parked = threading.Event()
    real_park = source_bus.park

    def spy(stop=None, **kw):
        parked.set()
        return real_park(stop, **kw)

    monkeypatch.setattr(source_bus, "park", spy)
    stop = threading.Event()
    name, call = hold(monkeypatch, tmp_path, ComposeIOBus(), stop)
    t = threading.Thread(target=call, daemon=True)
    t.start()
    try:
        assert parked.wait(5.0), "run() never reached park"
        second = singleton.acquire_singleton(name, str(tmp_path))
        assert second is None, "the singleton was released while run() was parked"
    finally:
        stop.set()
        t.join(3.0)


def test_a_peer_link_without_auto_reconnect_ends_after_a_failed_session(monkeypatch):
    """``auto_reconnect=False`` means ONE session, then the link ends, however the session ended. A
    session that FAILS (an exception the guard swallows) must not turn into a reconnect: that was the
    regression of putting the attempt under the guard."""
    from composeio.peer import link as link_mod

    attempts = []

    class Conn:
        def __init__(self, *_a, **_k):
            attempts.append(1)
            raise RuntimeError("injected: the session object cannot be built")

    monkeypatch.setattr(link_mod, "socket", types.SimpleNamespace(
        create_connection=lambda *_a, **_k: object()))
    monkeypatch.setattr(link_mod, "F", types.SimpleNamespace(**{**vars(link_mod.F), "MuxConn": Conn}))
    link = link_mod.PeerLink("127.0.0.1", 1, [], backoff_initial=0.005, backoff_max=0.01,
                             jitter=0.0, connect_timeout=0.01, auto_reconnect=False)
    link.start()
    try:
        assert _wait_for(lambda: not link._runner.is_alive(), timeout=3.0), (
            f"the link went on after a failed session with auto_reconnect=False ({len(attempts)} attempts)")
        assert len(attempts) == 1
    finally:
        link.stop()
