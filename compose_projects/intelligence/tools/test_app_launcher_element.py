"""A launch intent may name an element ([SPEC:CXC-INTENT-DELIVERY] [REQ-LAUNCH-INTENT-ELEMENT],
amending [CXC-LB-INTENT-BINDING] of spec 48).

`_app/<target>/open` MAY carry `{element: "<id>"}`, alone or beside `open`, inside or outside the bus
envelope. The launcher still opens on it; a row declared to take elements is started with
`--element <id>` (the intent is not retained, so an app that is starting cannot hear it), and a row
that is not declared so is started exactly as for `"open"`. The test drives the launcher's own bus leg
(`run`, with an in-process bus) and records each spawn's argv instead of starting a process.
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import app_launcher  # noqa: E402

from composebus.bus import ComposeIOBus  # noqa: E402


class _Dead:
    pid = 0

    def poll(self):
        return 0          # the window is gone at once, so every open spawns afresh


def _wait(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def test_scen_launch_intent_element_field(tmp_path, monkeypatch):
    """SCEN-LAUNCH-INTENT-ELEMENT-FIELD: with, without, falsy and malformed, for a row that takes
    elements and one that does not."""
    # no existing row sets the flag
    assert not [k for k, row in app_launcher.TARGET_TABLE.items() if row.takes_element]

    monkeypatch.setenv("COMPOSEIO_LOCK_DIR", str(tmp_path))
    spawned: list[list] = []
    monkeypatch.setattr(app_launcher.AppLauncher, "_spawn_argv",
                        lambda self, argv: (spawned.append(list(argv)), _Dead())[1])
    monkeypatch.setitem(app_launcher.TARGET_TABLE, "elemapp",
                        app_launcher.Target("elemapp", app_launcher.MODULE, module="elem_demo",
                                            flags=app_launcher.StartFlags(takes_element=True)))
    monkeypatch.setitem(app_launcher.TARGET_TABLE, "plainapp",
                        app_launcher.Target("plainapp", app_launcher.MODULE, module="plain_demo"))

    bus = ComposeIOBus("launch-element")
    stop = threading.Event()
    th = threading.Thread(target=app_launcher.run, args=("",), kwargs=dict(bus=bus, stop=stop),
                          daemon=True)
    th.start()
    try:
        assert _wait(lambda: any(p == app_launcher.INTENT_PATTERN for p, _cb in bus._pattern_subs)), \
            "the launcher never subscribed its intent family"

        def send(target, payload):
            before = len(spawned)
            bus.publish_state(f"_app/{target}/open", payload, source="agent")
            return spawned[before:]

        cases = [({"element": "bsg"}, "with"), ("open", "without"),
                 ({"element": "bsg", "open": False}, "falsy"), ({"element": "a b"}, "malformed"),
                 ({"val": {"element": "bsg"}}, "with, in the envelope")]
        elem = {why: send("elemapp", p) for p, why in cases}
        plain = {why: send("plainapp", p) for p, why in cases}
    finally:
        stop.set()
        th.join(5)

    base = [sys.executable, "-m", "elem_demo"]
    assert elem["with"] == [base + ["--element", "bsg"]], elem
    assert elem["without"] == [base], elem
    assert elem["falsy"] == [], elem
    assert elem["malformed"] == [base], elem
    assert elem["with, in the envelope"] == [base + ["--element", "bsg"]], elem
    # control: the row that takes no elements spawns as for "open", and the falsy case spawns nothing
    as_open = [[sys.executable, "-m", "plain_demo"]]
    assert plain["without"] == as_open, plain
    assert plain["with"] == plain["malformed"] == plain["with, in the envelope"] == as_open, plain
    assert plain["falsy"] == [], plain


@pytest.mark.parametrize("payload, element", [
    ({"element": "bsg"}, "bsg"), ({"val": {"element": "bsg", "open": True}}, "bsg"),
    ({"element": "a" * 32}, "a" * 32), ({"element": "a" * 33}, None),
    ({"element": "Bsg"}, None), ({"element": "9a"}, None), ({"element": 7}, None),
    ({"element": "a b"}, None), ({"element": "bsg\n"}, None), ("open", None), (True, None),
    ({"open": True}, None), (None, None)])
def test_parse_element(payload, element):
    """REQ-LAUNCH-INTENT-ELEMENT: a string matching [a-z][a-z0-9_]{0,31}, else None."""
    assert app_launcher.parse_element(payload) == element


# ---- an app that is already running ------------------------------------------------------------- #
class _Alive:
    pid = 4242

    def poll(self):
        return None       # the window stays open


def test_target_keeps_seven_arguments_and_carries_its_start_flags_in_one_object():
    """The limits gate (docs/function-limits.md): `Target.__init__` stood at 7 arguments and may
    not gain one, so `takes_element` rides with `transports` in one `StartFlags`."""
    import inspect
    params = [p for p in inspect.signature(app_launcher.Target.__init__).parameters if p != "self"]
    assert len(params) <= 7, params
    row = app_launcher.Target("t", app_launcher.MODULE, module="m",
                              flags=app_launcher.StartFlags(takes_element=True))
    assert (row.takes_element, row.transports) == (True, False)
    plain = app_launcher.Target("t", app_launcher.MODULE, module="m")
    assert (plain.takes_element, plain.transports) == (False, False)


# What every row of the table started with at abb0255: (kind, argv after the interpreter). A scene's
# path is made absolute by `_plan`, so it is compared relative to the repo.
ROWS_AT_BASE = {
    "composer": ["-m", "composeio.composer"],
    "graph": ["-m", "composeio.render.engine.runtime", "<scene>"],
    "docstore": ["-m", "composeio.render.engine.runtime", "<scene>", "--transports"],
    "busstore": ["-m", "composeio.render.engine.runtime", "<scene>", "--transports"],
    "bus": ["-m", "composeio.composer.monitor"],
}


def test_every_existing_row_starts_as_it_did():
    """Control for the move to `StartFlags`: no row's argv changed, `--transports` included."""
    launcher = app_launcher.AppLauncher(spawn=lambda argv: None)
    seen = {}
    for key, row in app_launcher.TARGET_TABLE.items():
        if row.kind in (app_launcher.SCENE, app_launcher.MODULE):
            _k, argv, _label = launcher._plan(row)
            assert argv is not None, (key, _label)
            seen[key] = ["<scene>" if a.endswith(".yaml") else a for a in argv[1:]]
    assert seen == ROWS_AT_BASE
    assert not [k for k, row in app_launcher.TARGET_TABLE.items() if row.takes_element]


def test_a_running_app_is_not_started_again_for_an_element(monkeypatch):
    """An element sent to an app whose window is alive spawns nothing (the
    running app hears the intent itself). Control: the first open spawned, and once the window has
    gone the element is handed to the new start."""
    spawned: list[list] = []
    proc = _Alive()
    launcher = app_launcher.AppLauncher(spawn=lambda argv: (spawned.append(list(argv)), proc)[1])
    monkeypatch.setitem(app_launcher.TARGET_TABLE, "elemapp",
                        app_launcher.Target("elemapp", app_launcher.MODULE, module="elem_demo",
                                            flags=app_launcher.StartFlags(takes_element=True)))
    base = [sys.executable, "-m", "elem_demo"]
    launcher.open("elemapp")
    assert spawned == [base]                                   # control: it was started
    status = launcher.open("elemapp", "bsg")
    assert spawned == [base], f"a running app was started again: {spawned}"
    assert status.startswith("already open (skip)"), status
    proc.poll = lambda: 0                                     # the window closes
    launcher.open("elemapp", "bsg")
    assert spawned == [base, base + ["--element", "bsg"]]
