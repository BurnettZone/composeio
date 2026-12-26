"""
A bus null reads as an unset name, and the board engine (cyd) and this one show the same thing.

Both engines read the same scene (cyd/test/configs/null_unset.compose.yaml) and the same step file
(cyd/test/configs/null_unset.golden.txt): a line '> name value' publishes, a line '= field=value ...'
says what the widgets must show.  The board engine's reader of the file is cyd/test/null_unset_host.cpp
(env native_null_unset).  If the two engines ever differ on a step, one of the two turns red.
"""

from __future__ import annotations

import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
PY_ROOT = os.path.abspath(os.path.join(HERE, os.pardir, os.pardir))
if PY_ROOT not in sys.path:
    sys.path.insert(0, PY_ROOT)

from composeio.render.engine.runtime import RenderApp

CONFIGS = os.path.abspath(os.path.join(PY_ROOT, os.pardir, "cyd", "test", "configs"))
SCENE = os.path.join(CONFIGS, "null_unset.compose.yaml")
STEPS = os.path.join(CONFIGS, "null_unset.golden.txt")


def _value(text: str):
    """the step file's value syntax: null, true, false, a number, or a "text" """
    if text == "null":
        return None
    if text in ("true", "false"):
        return text == "true"
    if text.startswith('"'):
        return json.loads(text)
    return float(text)


def _fmt_number(v: float) -> str:
    return "%g" % v


def _hex(colour) -> str:
    return "#%02X%02X%02X%02X" % tuple(colour)


def _observe(app: RenderApp) -> dict:
    app.render_frame()
    w = {x.widget_id: x for x in app.comp.root.iter_widgets()}
    return {
        "txt": w["txt"].text, "plain": w["plain"].text, "ex": w["ex"].text,
        "num": _fmt_number(w["num"].value), "bare": _fmt_number(w["bare"].value),
        "col": _hex(w["col"].fill_color), "vis": "1" if w["vis"].visible else "0",
        "lamp": str(w["lamp"].state),
    }


def _steps():
    """[(line number, kind, payload)] of the step file; kinds: fresh, publish, expect"""
    out = []
    with open(STEPS, encoding="utf-8") as f:
        for n, raw in enumerate(f, 1):
            line = raw.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            if line == "@fresh":
                out.append((n, "fresh", None))
            elif line.startswith("> "):
                name, _, val = line[2:].partition(" ")
                out.append((n, "publish", (name, _value(val))))
            elif line.startswith("= "):
                out.append((n, "expect", dict(t.split("=", 1) for t in line[2:].split(" "))))
            else:
                raise AssertionError("step file line %d not understood: %r" % (n, line))
    return out


def _new_app() -> RenderApp:
    app = RenderApp.from_file(SCENE, windowed=False)
    app.start()
    return app


def _run_step(app: RenderApp, step: tuple) -> None:
    n, kind, payload = step
    if kind == "publish":
        app.publish(payload[0], payload[1])
        return
    seen = _observe(app)
    for field, want in payload.items():
        assert seen[field] == want, "step file line %d: %s reads %r, wanted %r" % (n, field, seen[field], want)


def test_the_step_file_is_read_whole():
    steps = _steps()
    assert sum(1 for s in steps if s[1] == "fresh") == 4
    assert sum(1 for s in steps if s[1] == "expect") >= 19
    assert sum(1 for s in steps if s[1] == "publish" and s[2][1] is None) >= 20


def test_every_step_reads_as_the_step_file_says():
    app = None
    try:
        for step in _steps():
            if step[1] == "fresh":
                if app is not None:
                    app.stop()
                app = _new_app()
            else:
                _run_step(app, step)
    finally:
        if app is not None:
            app.stop()
