"""
A bus state whose value is null reads in a binding exactly as an unset namespace does: the attribute goes back to
what it held before the namespace spoke (the declared default, or the widget's own value).  It never reads as the
text "None", never keeps the last number or colour, never keeps a widget shown or lit.

  * bare and object-form bindings: text, number, colour, visibility (a widget's own primary `namespace:` is not
    an attribute binding: the widget's on_bus_state decides there, and this test does not speak for it);
  * the order of events: null first (a retained null at connect), a value, null again, a value again;
  * a namespace that is never seen keeps its default;
  * expressions already read null as unset (ns() is falsy);
  * a binding with a literal map: a null reads as unset, with and without a default, and a mapped value still maps;
  * a value published before the scene started is applied, and a null then goes to the default;
  * a binding wired while its namespace already holds a value (two tests that add a widget to the running scene:
    a text with a default, and a bare number): the null goes back to what the attribute held before that value,
    never to the value.
"""

from __future__ import annotations

import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
PY_ROOT = os.path.abspath(os.path.join(HERE, os.pardir, os.pardir))
if PY_ROOT not in sys.path:
    sys.path.insert(0, PY_ROOT)

from composeio.render.engine.runtime import RenderApp

CONFIG = {
    "design": {"width": 300, "height": 200},
    "widgets": [
        {"type": "label", "id": "txt", "text": {"namespace": "a/text", "default": "idle"}, "width": 100, "height": 20},
        {"type": "label", "id": "plain", "text": {"namespace": "a/plain"}, "width": 100, "height": 20},
        {"type": "label", "id": "ex", "text": {"expr": "ns('a/text') ? 'yes' : 'no'", "default": "d"},
         "width": 100, "height": 20},
        {"type": "rect", "id": "num", "width": 60, "height": 30, "opacity": {"namespace": "a/num", "default": 0.25}},
        {"type": "rect", "id": "num_bare", "width": 60, "height": 30, "opacity": "a/num2"},
        {"type": "rect", "id": "col", "width": 60, "height": 30,
         "fill_color": {"namespace": "a/col", "default": "#0000FF"}},
        {"type": "rect", "id": "vis", "width": 60, "height": 30, "visible": "a/vis"},
    ],
}
HOT_CONFIG = {"design": {"width": 300, "height": 200},
              "widgets": [{"type": "label", "id": "anchor", "text": "a", "width": 50, "height": 20}]}
MAP_CONFIG = {
    "design": {"width": 300, "height": 200},
    "widgets": [
        {"type": "label", "id": "md", "width": 80, "height": 20,
         "text": {"namespace": "m/d", "map": {"on": "ON", "off": "OFF"}, "default": "idle"}},
        {"type": "rect", "id": "mc", "width": 10, "height": 10,
         "fill_color": {"namespace": "m/c", "map": {"hot": "#FF0000", "cold": "#0000FF"}}},
    ],
}
VALUES = {"a/text": "x", "a/plain": "x", "a/num": 0.5, "a/num2": 0.75, "a/col": "#FF0000", "a/vis": True}


def _app() -> RenderApp:
    app = RenderApp.from_dict(CONFIG, windowed=False)
    app.start()
    return app


def _state(app: RenderApp) -> dict:
    app.render_frame()
    w = {x.widget_id: x for x in app.comp.root.iter_widgets()}
    return {
        "txt": w["txt"].text, "plain": w["plain"].text, "ex": w["ex"].text,
        "num": w["num"].opacity, "num_bare": w["num_bare"].opacity,
        "col": tuple(w["col"].fill_color), "vis": w["vis"].visible,
    }


def _publish_all(app: RenderApp, value_or_none) -> None:
    for ns, v in VALUES.items():
        app.publish(ns, v if value_or_none else None)


def test_never_seen_keeps_its_default():
    app = _app()
    try:
        s = _state(app)
        assert s["txt"] == "idle" and s["num"] == 0.25 and s["col"] == (0, 0, 255, 255) and s["vis"] is False
    finally:
        app.stop()


def test_null_after_a_value_reads_as_unset():
    app = _app()
    try:
        unset = _state(app)
        _publish_all(app, True)
        spoken = _state(app)
        assert spoken != unset and spoken["plain"] == "x" and spoken["num"] == 0.5 and spoken["vis"] is True
        _publish_all(app, False)                           # the producer's "nothing"
        assert _state(app) == unset
        assert _state(app)["plain"] != "None"
    finally:
        app.stop()


def test_null_first_then_a_value_then_null_then_a_value():
    app = _app()
    try:
        unset = _state(app)
        _publish_all(app, False)                           # a retained null at connect
        assert _state(app) == unset
        _publish_all(app, True)
        spoken = _state(app)
        assert spoken["txt"] == "x" and spoken["num"] == 0.5 and spoken["col"] == (255, 0, 0, 255)
        _publish_all(app, False)
        assert _state(app) == unset
        _publish_all(app, True)
        assert _state(app) == spoken
    finally:
        app.stop()


def test_a_value_that_is_not_null_is_not_touched():
    """falsy values are values: 0, False and the empty text are applied, not read as unset"""
    app = _app()
    try:
        app.publish("a/num", 0.0)
        app.publish("a/text", "")
        app.publish("a/vis", False)
        s = _state(app)
        assert s["num"] == 0.0 and s["txt"] == "" and s["vis"] is False
    finally:
        app.stop()


@pytest.mark.parametrize("ns", ["a/text", "a/num", "a/col"])
def test_one_null_leaves_the_other_names_alone(ns):
    app = _app()
    try:
        _publish_all(app, True)
        before = _state(app)
        app.publish(ns, None)
        after = _state(app)
        changed = {k for k in before if before[k] != after[k]}
        expected = {"a/text": {"txt", "ex"}, "a/num": {"num"}, "a/col": {"col"}}[ns]
        assert changed == expected, (ns, changed)
    finally:
        app.stop()


def test_a_value_that_arrived_before_the_scene_started_is_applied_and_a_null_goes_to_the_default():
    app = RenderApp.from_dict(CONFIG, windowed=False)
    app.publish("a/text", "early")
    app.start()
    try:
        assert _state(app)["txt"] == "early"
        app.publish("a/text", None)
        assert _state(app)["txt"] == "idle"
    finally:
        app.stop()


def _by_id(app: RenderApp) -> dict:
    app.render_frame()
    return {x.widget_id: x for x in app.comp.root.iter_widgets()}


def test_a_binding_wired_while_its_namespace_holds_a_value_goes_to_the_default_on_null():
    """the binding is wired after the value: the engine must note the attribute before applying that value"""
    app = RenderApp.from_dict(HOT_CONFIG, windowed=False)
    app.start()
    try:
        app.publish("q/hot", "early")
        app.render_frame()
        app.add_widget_live(app.comp.root, {"type": "label", "id": "hot", "width": 80, "height": 20,
                                            "text": {"namespace": "q/hot", "default": "idle"}})
        assert _by_id(app)["hot"].text == "early"      # the value that was already there is applied at wire time
        app.publish("q/hot", None)
        assert _by_id(app)["hot"].text == "idle"       # a null reads as unset: the default, not "early"
    finally:
        app.stop()


def test_a_bare_number_binding_wired_while_its_namespace_holds_a_value_goes_to_the_widgets_own_value():
    app = RenderApp.from_dict(HOT_CONFIG, windowed=False)
    app.start()
    try:
        app.add_widget_live(app.comp.root, {"type": "rect", "id": "r0", "width": 10, "height": 10})
        own = _by_id(app)["r0"].opacity
        app.publish("q/op", 0.3)
        app.add_widget_live(app.comp.root, {"type": "rect", "id": "r", "width": 10, "height": 10, "opacity": "q/op"})
        assert _by_id(app)["r"].opacity == 0.3
        app.publish("q/op", None)
        assert _by_id(app)["r"].opacity == own
    finally:
        app.stop()


def test_a_null_on_a_binding_with_a_map_reads_as_unset_and_a_mapped_value_still_maps():
    app = RenderApp.from_dict(MAP_CONFIG, windowed=False)
    app.start()
    try:
        w = _by_id(app)
        unset_colour = tuple(w["mc"].fill_color)
        assert w["md"].text == "idle"
        app.publish("m/d", "on")
        app.publish("m/c", "hot")
        w = _by_id(app)
        assert w["md"].text == "ON" and tuple(w["mc"].fill_color) == (255, 0, 0, 255)
        app.publish("m/d", None)
        app.publish("m/c", None)
        w = _by_id(app)
        assert w["md"].text == "idle", w["md"].text                          # with a default
        assert tuple(w["mc"].fill_color) == unset_colour, w["mc"].fill_color  # without one: the widget's own
        app.publish("m/d", "off")
        assert _by_id(app)["md"].text == "OFF"
    finally:
        app.stop()
