"""The countdown's `<subject>/at` with another writer, on a REAL mosquitto, real paho, real time.

usage: QA_TREE=<tree> python3 countdown_probe.py <scenario>
Scenarios (H shortened to HZ s on the transport class, so a renewal falls due every HZ/3 s):
  retained-before  another app's `/at` is RETAINED on the broker before `schedule()`. The
                   helper's subscribe hands it back retained. The new schedule must stand:
                   the service keeps its own target, every `/at` it sends carries it, and
                   `/in` counts to it.
  live-after       another app writes `/at` LIVE after `schedule()`. The service adopts it,
                   `/in` counts to the foreign time, and the service sends no more `/at`.
The foreign write comes from a SEPARATE process on its own bus (writer.py), so it reaches
the countdown only through the broker. Each judged line reads `ROW<n> <what>: PASS|FAIL`.
"""
from __future__ import annotations

import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
TREE = os.environ["QA_TREE"]
import qa_lib                                                   # noqa: E402
import composeio as _composeio_under_test                       # noqa: E402
assert os.path.abspath(_composeio_under_test.__file__).startswith(
    os.path.join(os.path.abspath(TREE), "python") + os.sep), (
    "this script imported composeio from outside the tree under test: "
    + _composeio_under_test.__file__)
import composebus                                               # noqa: E402
from composeio import source_bus                                # noqa: E402
from composeio.bus_clock import BusClock                        # noqa: E402
from composeio.countdown import CountdownService               # noqa: E402
from composeio.transport_mqtt import MQTTTransport              # noqa: E402

HZ = 6
MQTTTransport.RETAIN_EXPIRY_DEFAULT_S = HZ                      # H = 6 s, H/3 = 2 s
# The due-test fires at H/3 minus the countdown's 1 s tick, so renewals here are ~1 s
# apart; at the default H (24 h) the same rule gives 8 h less one second.
SUBJECT = "cylons/arrival"
AT_NS = f"{SUBJECT}/at"
AT_TOPIC = f"composeio/global/{AT_NS}"
IN_TOPIC = f"composeio/global/{SUBJECT}/in"
T0 = time.monotonic()


def out(*a):
    print(f"[{time.monotonic() - T0:6.2f}]", *a, flush=True)


def row(n, what, ok, detail=""):
    out(f"ROW{n} {what}: {'PASS' if ok else 'FAIL'}", detail)


def writer(port, value):
    import subprocess
    r = subprocess.run([sys.executable, os.path.join(HERE, "writer.py"), str(port), "raw",
                        AT_NS, "scene-app", json.dumps(value)],
                       env=dict(os.environ), capture_output=True, text=True, timeout=30)
    out("writer ->", r.stdout.strip(), (r.stderr.strip().splitlines() or [""])[-1][:160])


def run_ticks(clock, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        clock.tick_once(now=time.time())
        time.sleep(0.25)


def stall():
    """A runner that deschedules this process between the last tick and the judging
    (COUNTDOWN_PROBE_STALL_S, default 0): the slow-runner case, made deterministic."""
    time.sleep(float(os.environ.get("COUNTDOWN_PROBE_STALL_S", "0")))


def in_counts_to(clock, sn, target, settle_s=5.0):
    """`/in` is DERIVED once per tick (>= 1 s apart, then one broker hop to the sniffer),
    so a read at an arbitrary instant is up to a cadence old and `int()` of two clocks
    can differ by 2.  Judge the CONDITION, not the instant: keep ticking until the last
    `/in` the broker delivered is within 1 s of `target - now`, or `settle_s` passes.
    A countdown that really counts to the wrong time never satisfies it."""
    end = time.monotonic() + settle_s
    while True:
        li = last_in(sn)
        if li is not None and abs(li - (target - int(time.time()))) <= 1:
            return True, li
        if time.monotonic() >= end:
            return False, li
        run_ticks(clock, 0.25)


def countdown_at(sn, since=0.0):
    return [(t, json.loads(p)["val"]) for t, _, p, _, _ in sn.entries(AT_TOPIC)
            if t >= since and json.loads(p).get("src") == "countdown"]


def last_in(sn):
    rows = sn.entries(IN_TOPIC)
    return json.loads(rows[-1][2])["val"] if rows else None


def main():
    scenario = sys.argv[1]
    out("] composeio", _composeio_under_test.__file__)
    out("composebus", composebus.__file__)
    broker = qa_lib.Mosquitto(f"countdown-{scenario}")
    broker.start()
    sn = qa_lib.Sniffer(broker.port)
    try:
        now = int(time.time())
        foreign, new = now + 300, now + 600
        if scenario == "retained-before":
            writer(broker.port, foreign)                        # retained on the broker
        b = source_bus.acquire_bus(f"mqtt://127.0.0.1:{broker.port}", label="countdown-probe")
        qa_lib.wait_until(lambda: getattr(b._global, "_connected", False), 5)
        seen = []
        b.on_message(lambda m: seen.append(bool(getattr(m, "retained", False)))
                     if m.namespace == AT_NS and m.source == "scene-app" else None)
        clock = BusClock(autostart=False)
        svc = CountdownService(b, clock=clock)
        svc.schedule(SUBJECT, at_unix=new)
        if scenario == "retained-before":
            run_ticks(clock, 2 * HZ / 3 + 1.5)
            row(0, "the foreign copy was delivered retained", seen == [True], seen)
            row(1, "the new schedule stands", svc.active[SUBJECT].at_unix == new,
                svc.active[SUBJECT].at_unix)
            sends = countdown_at(sn)
            row(2, "every countdown /at carries the new time and it was renewed",
                len(sends) >= 3 and all(v == new for _, v in sends), sends)
            stall()
            ok, li = in_counts_to(clock, sn, new)
            row(3, "/in counts to the new time", ok, li)
        elif scenario == "live-after":
            run_ticks(clock, 1.0)
            written = time.monotonic()
            writer(broker.port, foreign)                        # live to the subscriber
            run_ticks(clock, 2 * HZ / 3 + 1.5)
            row(0, "the foreign write was delivered live", seen == [False], seen)
            row(1, "the live foreign write is adopted",
                svc.active[SUBJECT].at_unix == foreign, svc.active[SUBJECT].at_unix)
            after = countdown_at(sn, since=written)
            row(2, "the service sends no /at after the foreign write", after == [], after)
            stall()
            ok, li = in_counts_to(clock, sn, foreign)
            row(3, "/in counts to the foreign time", ok, li)
        else:
            raise SystemExit(f"unknown scenario {scenario!r}")
        svc.stop()
    finally:
        sn.close()
        broker.stop()


if __name__ == "__main__":
    main()
