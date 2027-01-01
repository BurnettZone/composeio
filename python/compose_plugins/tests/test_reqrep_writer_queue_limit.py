"""Owed endings count toward queue_bytes ONLY, never toward queue_limit, which keeps its 0.6
meaning for ordinary lines. So with the writer held:
(1) queue_limit ordinary EVENTs fill the queue and the next is dropped, whether or not endings are
owed; (2) many owed endings and no ordinary line: an EVENT still enters; (3) a reading child with
many owed endings is never stuck for their COUNT."""
import socket

from compose_plugins.runner import _Writer
from reqrep_helpers import LIVENESS_S
from wave2_helpers import wait_for


def held_writer(limit, byte_limit=10_000_000):
    a, b = socket.socketpair()
    a.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
    w = _Writer(a, [], limit, 300.0, lambda why: None)
    w.byte_limit = byte_limit
    w.start()
    assert w.put(None, b"H" * 400_000 + b"\n")             # the writer is held writing this
    assert wait_for(lambda: not w._waits, LIVENESS_S)       # ... once it has taken it off the queue
    return a, b, w


def test_queue_limit_keeps_its_0_6_meaning_with_and_without_owed_endings():
    rows = {}
    for owed in (0, 50):
        a, b, w = held_writer(limit=3)
        for _ in range(owed):
            w.put_command(b'{"ending":1}\n', None, True)
        kept = [w.put(None, b'{"e":%d}\n' % i) for i in range(4)]
        rows[owed] = (kept, w._stuck, w.dropped)
        w.close(); a.close(); b.close()
    print(f"\n{rows}")
    assert rows[0][0] == [True, True, True, False], rows      # 0.6: the 4th EVENT is dropped
    assert rows[50][0] == [True, True, True, False], rows     # the same with 50 endings owed
    assert rows[50][1] is None, rows                          # 50 owed > queue_limit: not stuck


def test_negative_control_the_writer_does_drop_at_queue_bytes():
    """Instrument check: the same harness does see a drop by bytes, so a 'kept' above means kept."""
    a, b, w = held_writer(limit=1000, byte_limit=1000)
    w.put_command(b"O" * 900 + b"\n", None, True)            # owed bytes take the room
    kept = w.put(None, b"E" * 200 + b"\n")
    w.close(); a.close(); b.close()
    assert kept is False
