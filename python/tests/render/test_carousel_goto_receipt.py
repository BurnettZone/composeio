"""The carousel widget's goto acts on every receipt ([SPEC:CXC-INTENT-DELIVERY]
[REQ-CAROUSEL-WIDGET-GOTO-RECEIPT], amending [CXC-PRIM-CAROUSEL-BIND]).

A goto is an instruction: the render engine declares a carousel's `goto_ns` a command and hands every
receipt of it to the widget (`ComposeIOBus.subscribe_receipts`), so the same index sent twice snaps
twice, and a retained copy left on a broker never moves a strip that starts late: it rests on its
`initial_index`. The late strip runs against a REAL mosquitto on 127.0.0.1 (free port, no
persistence); without `mosquitto` on the PATH that half skips, saying so, after the first has run.
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
PY_ROOT = os.path.abspath(os.path.join(HERE, os.pardir, os.pardir))
if PY_ROOT not in sys.path:
    sys.path.insert(0, PY_ROOT)

from composebus.bus import ComposeIOBus                      # noqa: E402
from composebus.namespace import Scope                       # noqa: E402
from composeio.render.engine.runtime import RenderApp        # noqa: E402

GOTO = "launcher/goto"
SPACING = 425.0


def _cfg(n=3, **car):
    tiles = [{"image": f"bus://none/tile{i}.png", "label": f"Tile {i}"} for i in range(n)]
    spec = {"type": "carousel", "id": "car", "x": 0, "y": 0, "spacing": SPACING,
            "tile_width": 260, "tile_height": 260, "tiles": tiles,
            "goto_ns": GOTO, "index_ns": "launcher/index"}
    spec.update(car)
    return {"design": {"width": 1080, "height": 620, "background": [12, 14, 20]},
            "widgets": [spec]}


def _car(app):
    return {w.widget_id: w for w in app.comp.root.iter_widgets()}["car"]


def _settle(app, car, t0):
    """Drive render frames until the snap settles; returns the clock reached."""
    t = t0
    while car._controller.state == "snapping" and t < t0 + 2.0:
        t += 0.05
        app.render_frame_at(t)
    return t


def _goto(app, car, bus, index, t):
    bus.publish_state(GOTO, index, source="agent")
    app.drain_updates()
    return _settle(app, car, t)


def _swipe_right(app, car, t):
    """One rightward swipe (one tile toward index 0)."""
    car._clock = lambda: t
    r = car.arranged_rect
    cx, cy = r.x + r.w / 2, r.y + r.h / 2
    car.on_pointer_down(cx, cy)
    car.on_pan(100, 0)
    car.on_pointer_up(cx + 100, cy)
    return _settle(app, car, t)


def _first_strip() -> list[str]:
    """goto 2, swiped to 0, goto 2 again: settles on tile 2 both times."""
    problems: list[str] = []
    app = RenderApp.from_dict(_cfg(initial_index=0), windowed=False)
    app.start()
    app.drain_updates()
    app.render_frame()
    car = _car(app)
    try:
        t = _goto(app, car, app.bus, 2, 0.0)
        if car._controller.current_index() != 2:
            problems.append(f"first goto 2: strip on {car._controller.current_index()}")
        t = _swipe_right(app, car, t + 1.0)
        t = _swipe_right(app, car, t + 1.0)
        if car._controller.current_index() != 0:
            problems.append(f"premise: two swipes left the strip on "
                            f"{car._controller.current_index()}, not 0")
        _goto(app, car, app.bus, 2, t + 1.0)
        if car._controller.current_index() != 2 or car.position != pytest.approx(2.0):
            problems.append(f"second goto 2 (same value): strip on "
                            f"{car._controller.current_index()} at {car.position}, not 2")
    finally:
        app.stop()
    return problems


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _wait(pred, timeout=10.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


def _late_strip(tmp_path) -> list[str]:
    """A retained `launcher/goto` 2 sits on a real broker; a strip that starts after it rests on
    its initial_index, and the copy was seen and dropped (the control that it arrived at all)."""
    from composeio.transport_mqtt import MQTTTransport
    problems: list[str] = []
    port = _free_port()
    conf = tmp_path / "mosquitto.conf"
    conf.write_text(f"listener {port} 127.0.0.1\nallow_anonymous true\n")
    broker = subprocess.Popen([shutil.which("mosquitto"), "-c", str(conf)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    pub = app = bus = None
    try:
        assert _wait(lambda: _port_open(port)), "mosquitto did not come up"
        pt = MQTTTransport(broker="127.0.0.1", port=port, client_id="goto-pub")
        pub = ComposeIOBus("goto-pub", global_transport=pt)
        pub.register_namespace(GOTO, "json", scope=Scope.GLOBAL)   # undeclared: it retains
        pub.start(announce_time=False)
        assert _wait(lambda: pt.is_connected)
        pub.publish_state(GOTO, 2, source="agent")
        time.sleep(0.5)
        pub.stop()
        pub = None

        lt = MQTTTransport(broker="127.0.0.1", port=port, client_id="goto-late")
        bus = ComposeIOBus("goto-late", global_transport=lt)
        app = RenderApp.from_dict(_cfg(initial_index=1), windowed=False, bus=bus)
        app.start()
        bus.start(announce_time=False)
        assert _wait(lambda: lt.is_connected)
        car = _car(app)
        if not _wait(lambda: bus.get_namespace(GOTO).retained_dropped >= 1, 5.0):
            problems.append("late strip: the retained goto was not dropped as a command "
                            f"(retained_dropped={bus.get_namespace(GOTO).retained_dropped})")
        time.sleep(0.3)
        app.drain_updates()
        _settle(app, car, 0.0)
        if car._controller.current_index() != 1 or car.position != pytest.approx(1.0):
            problems.append(f"late strip: moved to {car._controller.current_index()} "
                            f"at {car.position} by a retained goto; initial_index is 1")
    finally:
        if app is not None:
            app.stop()
        if bus is not None:
            bus.stop()
        if pub is not None:
            pub.stop()
        broker.terminate()
        broker.wait(10)
    return problems


def _port_open(port) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
        return True
    except OSError:
        return False


def test_scen_carousel_selection_repeated_goto(tmp_path):
    """SCEN-CAROUSEL-SELECTION-REPEATED-GOTO: the same index twice snaps twice; a retained goto
    never moves a late strip off its initial_index."""
    problems = _first_strip()
    if shutil.which("mosquitto") is None:
        assert not problems, "\n".join(problems)
        pytest.skip("first strip passed; no `mosquitto` on PATH: the late strip was NOT run")
    pytest.importorskip("paho.mqtt.client")
    problems += _late_strip(tmp_path)
    assert not problems, "\n".join(problems)


# ---- a strip added later, an older composebus, a command declared first ------------------------- #
def test_a_strip_added_later_does_not_replay_a_goto():
    """A strip hot-added while the bus holds a goto rests on its
    initial_index (an instruction is never replayed from the current value). Control: the next
    goto moves it, so it is wired."""
    app = RenderApp.from_dict({"design": {"width": 1080, "height": 620},
                               "widgets": [{"type": "stack", "id": "col", "children": []}]},
                              windowed=False)
    app.start()
    try:
        app.bus.publish_state(GOTO, 2, source="agent")
        assert app.bus.get_state(GOTO) == 2          # premise: a replay would have a goto to hand on
        col = {w.widget_id: w for w in app.comp.root.iter_widgets()}["col"]
        app.add_widget_live(col, _cfg(initial_index=1)["widgets"][0])
        app.drain_updates()
        car = _car(app)
        t = _settle(app, car, 0.0)
        assert car._controller.current_index() == 1, \
            f"a hot-added strip moved to {car._controller.current_index()}; initial_index is 1"
        _goto(app, car, app.bus, 2, t + 1.0)
        assert car._controller.current_index() == 2   # control: the goto reaches it
    finally:
        app.stop()


class _OldBus(ComposeIOBus):
    """A bus whose composebus predates `subscribe_receipts` (as PyPI's 0.1.6 does)."""

    @property
    def subscribe_receipts(self):
        raise AttributeError("subscribe_receipts")


def test_a_composebus_without_subscribe_receipts_is_named_not_an_attribute_error():
    """A carousel on a composebus without the call says which composebus it needs. Control:
    the same scene builds on this tree's bus."""
    with pytest.raises(Exception) as caught:
        RenderApp.from_dict(_cfg(), windowed=False, bus=_OldBus("old-kernel"))
    assert type(caught.value).__name__ == "KernelTooOld", repr(caught.value)
    text = str(caught.value)
    assert "composebus 0.1.7 or later" in text and "ComposeIOBus.subscribe_receipts" in text, text
    app = RenderApp.from_dict(_cfg(), windowed=False, bus=ComposeIOBus("new-kernel"))
    assert _car(app) is not None


class _BrokerAtSubscribe:
    """A transport that hands the bus a broker's retained copy of the goto at the moment the name
    is subscribed, as MQTT does on a SUBSCRIBE: on a started bus that copy lands between two
    adjacent lines of the wiring, so it is the copy a command declared AFTER the subscribe lets in."""

    kind = "brokerlike"
    transport_id = "brokerlike"

    def __init__(self):
        self.alls: list = []
        self.handed = 0

    def subscribe(self, ns, cb):
        if ns != GOTO or not self.alls:
            return
        from composebus.transport import BusMessage, MessageType
        copy = BusMessage(namespace=GOTO, type=MessageType.STATE, value=2, source="agent",
                          scope="global")
        copy.retained = True
        self.handed += 1
        for deliver in list(self.alls):
            deliver(copy)

    def subscribe_all(self, cb):
        self.alls.append(cb)

    def subscribe_pattern(self, pattern):
        pass

    def unsubscribe(self, ns, cb):
        pass

    def send(self, message):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    @property
    def is_connected(self):
        return True


def test_a_retained_goto_handed_over_at_subscribe_is_dropped_because_the_command_was_declared_first():
    """The command is declared before the subscribe: a strip hot-added to a
    started bus whose transport hands over a retained goto 2 at the subscribe rests on its
    initial_index, and the copy is counted as a dropped retained command. Controls: the copy was
    really handed over, and a live goto then moves the strip."""
    t = _BrokerAtSubscribe()
    bus = ComposeIOBus("late-sub", global_transport=t)
    bus.start(announce_time=False)
    app = RenderApp.from_dict({"design": {"width": 1080, "height": 620},
                               "widgets": [{"type": "stack", "id": "col", "children": []}]},
                              windowed=False, bus=bus)
    app.start()
    try:
        col = {w.widget_id: w for w in app.comp.root.iter_widgets()}["col"]
        app.add_widget_live(col, _cfg(initial_index=1)["widgets"][0])
        app.drain_updates()
        car = _car(app)
        t_end = _settle(app, car, 0.0)
        assert t.handed == 1, "premise: the transport never handed over the retained copy"
        assert bus.get_namespace(GOTO).retained_dropped == 1, \
            f"the retained goto was acted on, not dropped (retained_dropped=" \
            f"{bus.get_namespace(GOTO).retained_dropped})"
        assert car._controller.current_index() == 1, \
            f"a retained goto moved the strip to {car._controller.current_index()}; initial_index is 1"
        _goto(app, car, bus, 2, t_end + 1.0)
        assert car._controller.current_index() == 2   # control: a live goto reaches it
    finally:
        app.stop()
        bus.stop()
