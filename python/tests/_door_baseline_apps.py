"""Two ComposeApps with NO command dictionary, and the recording of everything they put on a bus.

[REQ-DOOR-DICT-PRESENCE] SCEN-DOOR-DICT-PRESENCE-NONE. The recording of origin/main (before the
command dictionary existed) is `door_no_dictionary_baseline.json` beside this file; the test
records the same apps on this tree and compares. To record it again, run this file with the
composeio of the commit to compare against first on the path:

    PYTHONPATH=<that tree>/python/composebus:<that tree>/python python tests/_door_baseline_apps.py \
        <commit> > tests/door_no_dictionary_baseline.json

What is recorded, from start() through stop(): every message on the broker (sender, retain flag,
name, type, source, value or event and data), every subscription a transport was asked for, both
buses' message logs and the external bus's namespaces. Only what changes run to run is masked:
the wall clock (`ts`, the `_bus/time` value), sequence numbers and the heartbeat's uptime.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

from composeio.app import AppModule, ComposeApp
from composeio.bus import ComposeIOBus

try:
    from ._door_hub import Hub
except ImportError:          # run as a script, to record the baseline
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from _door_hub import Hub

YAML = """
app:
  id: baseline-config
namespaces:
  - name: line_speed
    state_engine: continuous_0_255
    export: true
  - name: alarm
    state_engine: binary
    export: true
    export_as: plant/alarm
    access: {publish: [baseline-config], subscribe: any}
  - name: setpoint
    state_engine: continuous_0_255
    import: true
    import_from: remote/setpoint
  - name: events
    state_engine: json
    mode: log
    retention: 5
    export: true
"""


class Counter(AppModule):
    MODULE_NAME = "counter"

    def on_ready(self):
        self.publish_state("test_progress", 7)


class BaselineApp(ComposeApp):
    """The shape of the apps of python/tests: exports, an import, an _app/ route, a module."""

    APP_ID = "baseline-app"

    def setup(self):
        self.register("test_status", engine="enum", values=["idle", "running"], export=True)
        self.register("test_progress", engine="continuous_0_255", export=True)
        self.register("_app/mode", engine="enum", values=["idle", "setup"])
        self.route_external("_app/mode", "baseline/mode")
        self.register("remote_cmd", engine="json")
        self.import_namespace("remote/cmd", "remote_cmd")
        self.add_module(Counter())

    def on_ready(self):
        self.publish("test_status", "running")
        self.publish("_app/mode", "setup")


def _mask(wire: dict) -> dict:
    out = {k: v for k, v in wire.items() if k not in ("ts", "seq")}
    if out.get("ns") == "_bus/time":
        out["val"] = "<clock>"
    if out.get("ns") == "_bus/heartbeat" and isinstance(out.get("val"), dict):
        out["val"] = {**out["val"], "uptime_s": "<uptime>"}
    return out


def _log_of(bus) -> list:
    return [_mask(m.to_json()) for m in bus.message_log]


def record(app: ComposeApp) -> dict:
    """Start `app` on a fresh hub, let a peer publish to it (its import, and a name shaped like
    a tell), stop it: everything it did."""
    hub = Hub()
    port = hub.port("app")
    app.connect_transport_instance("hub", port)
    app.start()
    peer = ComposeIOBus(bus_id="peer")
    peer.attach_connector(hub.port("peer"), "global")
    peer.start(announce_time=False)
    for name, value in (("remote/cmd", {"go": 1}), ("remote/setpoint", 9),
                        (f"{app.status()['app_id']}/cmd/set_mode", {"mode": "idle"})):
        peer.publish_state(name, value, source="agent-a1")
    peer.stop()
    app.stop()
    return {"broker": [_mask(m) for m in hub.log], "subscriptions": port.sub_calls,
            "external_log": _log_of(app.external_bus), "internal_log": _log_of(app.internal_bus),
            "external_namespaces": sorted(app.external_bus.namespaces)}


def config_app(cls=ComposeApp) -> ComposeApp:
    with tempfile.NamedTemporaryFile("w", suffix=".compose.yaml", delete=False) as f:
        f.write(YAML)
    try:
        return cls.from_config(f.name)
    finally:
        os.unlink(f.name)


def record_all() -> dict:
    return {"programmatic": record(BaselineApp()), "from_config": record(config_app())}


if __name__ == "__main__":
    import composeio
    print(json.dumps({"recorded_from": sys.argv[1] if len(sys.argv) > 1 else "?",
                      "composeio": os.path.dirname(composeio.__file__).split(os.sep)[-3:],
                      "apps": record_all()}, indent=1, sort_keys=True))
