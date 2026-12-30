"""[CXC-R-DAMAGE-NO-LOST-UPDATE] a frame that ends must not strand an update.

THE DEFECT (reported on a BSG engine-thrust panel, 2026-12-29): two bus states
published back to back; the second name's value was received and kept, yet its
segments were not repainted until a later update on ANY name repainted.

THE MECHANISM.  ``schedule_update`` is called from a bus/MQTT thread and does
``queue.put(...)`` then ``self._dirty = True``.  A frame drains only what was
queued when it began (the frame boundary is deliberate, see
``test_a_scheduled_update_that_reschedules_itself_lands_NEXT_frame``), draws for
milliseconds, and ended with an unconditional ``self._dirty = False``.  An update
queued AFTER the drain's snapshot and BEFORE that write left the item in the queue
with the dirty flag clear: the run loop (``if self._dirty: render_dirty()``) then
idles until something else dirties it.

The interleaving is forced here deterministically (no sleeps, no broker): a
second thread publishes from inside the frame, between the drain and the end of
the frame -- exactly where the window is.  It is parametrized over EVERY frame
entry point that ends a frame, so a future frame method that copies the
unconditional clear fails the same way.  Cross-checked live (own broker, real
run loop, framebuffer read back through SDL's renderer) in the investigation's
FINDINGS.md: 7 stale glass states in 300 pairs before the fix.
"""

from __future__ import annotations

import os
import sys
import threading

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
PY_ROOT = os.path.abspath(os.path.join(HERE, os.pardir, os.pardir))
if PY_ROOT not in sys.path:
    sys.path.insert(0, PY_ROOT)

from composeio.render.engine.runtime import RenderApp  # noqa: E402

CFG = {
    "app": {"id": "lost-update"},
    "design": {"width": 240, "height": 120, "fixed-size": True,
               "background": "#000000"},
    "widgets": [{
        "type": "pixel_stack", "id": "scene", "width": 240, "height": 120,
        "children": [
            {"type": "label", "id": "lbl_a", "x": 0, "y": 0, "w": 100, "h": 30,
             "text": {"namespace": "t/a", "default": "0"}},
            {"type": "label", "id": "lbl_b", "x": 0, "y": 40, "w": 100, "h": 30,
             "text": {"namespace": "t/b", "default": "0"}},
        ],
    }],
}


def _find(w, wid):
    if getattr(w, "widget_id", None) == wid:
        return w
    for ch in getattr(w, "children", []) or []:
        r = _find(ch, wid)
        if r is not None:
            return r
    return None


def _publish_from_another_thread(app, ns, value):
    t = threading.Thread(
        target=lambda: app.bus.publish_state(ns, value, source="bus-thread"))
    t.start()
    t.join()


# every method that ends a frame by clearing the dirty flag, with the step it
# runs AFTER its drain (the window the late update is injected into).  tick is
# the headless path: it has no layout, so its mid-frame step is the output
# publish.
FRAME_ENTRIES = [
    pytest.param(lambda app: app.render_dirty(), "_layout", id="render_dirty"),
    pytest.param(lambda app: app.render_frame(), "_layout", id="render_frame"),
    pytest.param(lambda app: app.render_frame_at(0.0), "_layout",
                 id="render_frame_at"),
    pytest.param(lambda app: app.tick(0.0), "_publish_outputs", id="tick"),
]


def _after_step(app, step, action):
    """Wrap ``app.<step>`` so that ``action()`` runs once, right after it."""
    real = getattr(app, step)
    fired = []

    def wrapped(*a, **kw):
        r = real(*a, **kw)
        if not fired:
            fired.append(True)
            action()
        return r

    setattr(app, step, wrapped)
    return real, fired


@pytest.mark.parametrize("run_frame, step", FRAME_ENTRIES)
def test_an_update_queued_during_a_frame_is_painted_by_the_loop(run_frame, step):
    app = RenderApp.from_dict(CFG, windowed=False)
    app.start()
    try:
        lbl_a, lbl_b = _find(app.comp.root, "lbl_a"), _find(app.comp.root, "lbl_b")
        # quiesce the scene's own start-up updates
        for _ in range(5):
            run_frame(app)

        # the FIRST name arrives: the loop sees dirty and runs a frame ...
        _publish_from_another_thread(app, "t/a", 11)
        assert app._dirty

        # ... and the SECOND name arrives while that frame is in progress,
        # i.e. after its drain snapshot, before it ends.
        real, fired = _after_step(
            app, step, lambda: _publish_from_another_thread(app, "t/b", 22))
        run_frame(app)
        setattr(app, step, real)
        assert fired, "the frame never reached %s; the test did not interleave" % step

        # the run loop's own rule (RenderApp.run): a frame happens iff _dirty.
        for _ in range(3):
            if app._dirty:
                run_frame(app)

        assert str(lbl_a.text) == "11"
        assert str(lbl_b.text) == "22", (
            "the second update was received (bus holds %r) but never reached the "
            "widget: the frame ended with the dirty flag clear and %d update(s) "
            "still queued" % (app.bus.get_state("t/b"), app._update_queue.qsize()))
        assert app._update_queue.qsize() == 0
    finally:
        app.stop()


@pytest.mark.parametrize("run_frame, step", FRAME_ENTRIES)
def test_a_frame_never_ends_clean_with_work_still_queued(run_frame, step):
    """The invariant stated flat: when a frame returns, ``queue non-empty``
    implies ``_dirty`` (so the loop will run the next frame)."""
    app = RenderApp.from_dict(CFG, windowed=False)
    app.start()
    try:
        for _ in range(5):
            run_frame(app)
        real, _ = _after_step(
            app, step, lambda: _publish_from_another_thread(app, "t/b", 5))
        _publish_from_another_thread(app, "t/a", 3)
        run_frame(app)
        setattr(app, step, real)
        assert app._update_queue.qsize() == 0 or app._dirty
    finally:
        app.stop()
