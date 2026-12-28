"""The re-raise. Who receives a hook's error, and is anything left blocked."""
import json, threading, time, itertools, logging
from datetime import timedelta
import pytest
from common import *


def frame(tmp_path):
    p = tmp_path / "d"
    p.write_bytes(b'{"_ctl":"degraded","reason":"a"}\n')
    return str(p)


def test_another_threads_hook_error_reaches_the_reader(tmp_path):
    desk = desk_(tmp_path, level="subprocess", mode="answer")
    entered, go = threading.Event(), threading.Event()
    heard = []
    def hook(domain, status):
        heard.append(status[:50])
        if status == "degraded(a)":
            entered.set(); go.wait(30)
        if status == "degraded(main)":
            raise RuntimeError("hook raised on the MAIN thread's status")
    desk.host.publish_status = hook
    desk.do("owner", wait=False, raw=frame(tmp_path))
    assert entered.wait(30)
    got = []
    try:
        desk.pm._set_status("owner", "degraded(main)")
    except RuntimeError as e:
        got.append(str(e))
    go.set(); time.sleep(1.5)
    st = desk.pm.status("owner")
    run = desk.pm.running("owner")
    print(f"\nCROSS: main got {got}; status {st[:90]!r}; child alive {run.proc.poll() is None}; heard {heard}")
    desk.close()


@pytest.mark.parametrize("level", ["inprocess", "subprocess"])
def test_hook_raises_on_every_status(tmp_path, level):
    desk = desk_(tmp_path, level=level, mode="silent")
    count = [0]
    def hook(domain, status):
        count[0] += 1
        raise RuntimeError(f"raise #{count[0]} on {status[:20]}")
    desk.host.publish_status = hook
    died = []
    threading.excepthook = lambda a: died.append(repr(a.exc_value)[:60])
    def call(name, fn):
        box = []
        def run():
            try:
                box.append(("ret", str(fn())[:50]))
            except BaseException as e:
                box.append(("raise", str(e)[:60], "ctx=" + str(e.__context__)[:40]))
        t = threading.Thread(target=run, daemon=True); t.start(); t.join(40)
        print(f"  {level} {name}: {box or 'BLOCKED'}; state={desk.pm.state('owner')} status={desk.pm.status('owner')[:45]!r} "
              f"running={desk.pm.running('owner') is not None}")
        assert box
    print()
    call("disable", lambda: desk.pm.disable("owner", operator="op"))
    call("disable-again", lambda: desk.pm.disable("owner", operator="op"))
    call("enable", lambda: desk.pm.enable("owner", operator="op"))
    call("resume", lambda: desk.pm.resume("owner"))
    call("resume-again", lambda: desk.pm.resume("owner"))
    call("tick", lambda: desk.pm.tick())
    call("close", lambda: desk.pm.close())
    for t in getattr(desk.pm, "_tellers", {}).values():
        print(f"  teller: telling={t._telling} waiting={len(t._waiting)} raised={t.raised}")
    print(f"  hook calls {count[0]}; threads died {died}")
    desk.close()
