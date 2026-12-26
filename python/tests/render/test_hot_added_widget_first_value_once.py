"""A hot-added widget gets the current value ONCE, over MQTT and in process ([CXC-ICP-REBIND]).

The value has one owner, the render runtime. The bus hands a widget that joins a name it already subscribes
nothing (`ComposeIOBus.subscribe` returns False), and over MQTT the broker sends nothing for the join (the
name is already live on the connection), so the runtime seeds the widget from `get_state`, as on main. A
`chat_thread` appends a bubble on each value, so a second delivery is a second bubble. Controls: the widget
that was there from the start shows the value once, and over MQTT a pattern widget added later (a NEW broker
filter, so the broker's retained copy reaches it) shows it once.
"""
from __future__ import annotations

import os
import time

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")

from composebus.bus import ComposeIOBus                      # noqa: E402
from composebus.namespace import Scope                       # noqa: E402
from composeio.render.engine.runtime import RenderApp        # noqa: E402

from ..test_mqtt_overlap_delivers_once import _bus, _wait, broker  # noqa: E402,F401  (a fixture)

NS = "thread/narration"
HELLO = {"from": "narrator", "text": "hello", "ts": 1}


def _cfg():
    return {"design": {"width": 600, "height": 600, "background": [0, 0, 0]},
            "widgets": [{"type": "pixel_stack", "id": "root", "x": 0, "y": 0, "width": 600,
                         "height": 600, "children": [
                             {"type": "chat_thread", "id": "first", "namespaces": [NS],
                              "width": 300, "height": 300}]}]}


def _pump(app, t=1.0):
    end = time.monotonic() + t
    while time.monotonic() < end:
        app.drain_updates()
        time.sleep(0.02)


def _bubbles(app) -> dict:
    widgets = {w.widget_id: w for w in app.comp.root.iter_widgets()}
    return {wid: [m.payload.get("text") for m in widgets[wid]._messages]
            for wid in ("first", "late", "fam") if wid in widgets}


def _hot_add(app):
    parent = {w.widget_id: w for w in app.comp.root.iter_widgets()}["root"]
    app.add_widget_live(parent, {"type": "chat_thread", "id": "late", "namespaces": [NS],
                                 "x": 0, "y": 300, "width": 300, "height": 300})
    _pump(app)
    app.add_widget_live(parent, {"type": "chat_thread", "id": "fam", "namespaces": ["thread/*"],
                                 "x": 300, "y": 0, "width": 300, "height": 300})
    _pump(app)
    return _bubbles(app)


def test_over_mqtt_a_hot_added_widget_shows_the_value_once(broker):
    from composeio.transport_mqtt import MQTTTransport
    pub, _ = _bus(broker.port, "narrator")
    pub.register_namespace(NS, "json", scope=Scope.GLOBAL)
    pub.publish_state(NS, HELLO, source="narrator")
    time.sleep(0.3)
    t = MQTTTransport(broker="127.0.0.1", port=broker.port, client_id=f"surface-{broker.port}")
    bus = ComposeIOBus("surface", global_transport=t)
    app = RenderApp.from_dict(_cfg(), windowed=False, bus=bus)
    try:
        bus.start(announce_time=False)
        assert _wait(lambda: t.is_connected)
        app.start()
        _pump(app)
        got = _hot_add(app)
        assert got == {"first": ["hello"], "late": ["hello"], "fam": ["hello"]}, got
    finally:
        app.stop()
        bus.stop()
        pub.stop()


def test_in_process_a_hot_added_widget_shows_the_value_once():
    bus = ComposeIOBus("in-process")
    bus.register_namespace(NS, "json")
    app = RenderApp.from_dict(_cfg(), windowed=False, bus=bus)
    try:
        bus.start(announce_time=False)
        app.start()
        bus.publish_state(NS, HELLO, source="narrator")
        _pump(app)
        got = _hot_add(app)
        assert (got["first"], got["late"]) == (["hello"], ["hello"]), got
    finally:
        app.stop()
        bus.stop()
