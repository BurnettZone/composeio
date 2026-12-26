"""A ComposeIO app that never opens a media lane (not a test module): the probe of the
optional-layer baseline (REQ-MEDIA-OPTIONAL-LAYER).

usage: python _plain_app.py <port> <client id>
Subscribes a name and a pattern, publishes two states, then stops. Prints one JSON line: the
composeio / composebus / compose_plugins / paho modules it imported, every module it imported
(`all_modules`), the file of every module that has one (`files`) and its thread names.
"""
from __future__ import annotations

import json
import sys
import threading
import time


def main() -> int:
    from composeio.bus import ComposeIOBus
    from composeio.namespace import Scope
    from composeio.transport_mqtt import MQTTTransport
    import composeio.app  # noqa: F401 - the app layer is part of what is imported
    port, cid = int(sys.argv[1]), sys.argv[2]
    t = MQTTTransport(broker="127.0.0.1", port=port, client_id=cid)
    bus = ComposeIOBus(bus_id=cid, global_transport=t)
    bus.register_namespace("mltest/plain/rate", "json", scope=Scope.GLOBAL, refresh_interval=5.0)
    bus.start(announce_time=False)
    end = time.monotonic() + 10
    while not t.is_connected and time.monotonic() < end:
        time.sleep(0.02)
    bus.subscribe("mltest/plain/x", lambda *a: None)
    bus.subscribe_pattern("mltest/plain/p/*", lambda *a: None)
    bus.publish_state("mltest/plain/y", {"n": 1})
    bus.publish_state("mltest/plain/rate", 2)
    time.sleep(0.5)
    mods = sorted(m for m in sys.modules
                  if m.split(".")[0] in ("composeio", "composebus", "compose_plugins", "paho"))
    all_mods = sorted(sys.modules)
    files = sorted({f for m in list(sys.modules.values())
                    if isinstance(f := getattr(m, "__file__", None), str)})
    threads = sorted(th.name for th in threading.enumerate())
    t.stop()
    print(json.dumps({"modules": mods, "all_modules": all_mods, "files": files,
                      "threads": threads}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
