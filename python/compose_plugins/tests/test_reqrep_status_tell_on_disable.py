"""What the host hears on disable, for a failed run and for a child that ignores stop."""
import os, signal, threading, time
from common import *


def test_disable_of_a_failed_child(tmp_path):
    desk = desk_(tmp_path, level="subprocess", mode="silent")
    heard = []
    desk.host.publish_status = lambda d, s: heard.append(s[:30])
    os.kill(desk.pm.running("owner").pid, signal.SIGKILL)
    assert wait_for(lambda: desk.pm.status("owner").startswith("failed"), 30)
    desk.pm.disable("owner", operator="op"); time.sleep(.5)
    print(f"\nFAILED-DISABLE: heard {heard}; status {desk.pm.status('owner')}")
    desk.close()


def test_child_that_does_not_stop_in_time(tmp_path):
    desk = desk_(tmp_path, level="subprocess", mode="silent")
    heard = []
    desk.host.publish_status = lambda d, s: heard.append(s[:40])
    run = desk.pm.running("owner")
    os.kill(run.pid, signal.SIGSTOP)
    desk.pm.disable("owner", operator="op"); run._reader.join(20); time.sleep(.5)
    print(f"\nHUNG-CHILD-DISABLE: heard {heard}; status {desk.pm.status('owner')}; superseded {desk.pm.statuses_superseded}")
    desk.close()
