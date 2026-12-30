"""The link of a real child in the tests of request and reply holds the same bytes on every kernel.

Tests that stop a child (SIGSTOP) and then say which requests are ``written``, ``writing`` or ``queued``
depend on how many bytes the link takes in before the writer waits. The kernel decides that when the test
does not: about 8 KiB on macOS, about 208 KiB on Linux (net.core.wmem_default). On macOS the tests passed;
on the Linux runner ``test_child_killed_with_lines_written_half_written_and_queued`` failed, and a run of
failing tests that each wait out LONG (60 s) used the job's 45 minutes. ``Desk`` now holds each link to
LINK_BYTES; this file is the instrument that says so.
"""
from __future__ import annotations

import socket

from compose_plugins.runner import make_socketpair
from reqrep_helpers import LINK_BYTES, Desk, link_capacity

#: the largest request that the tests of a stopped child send is 65,000 bytes: a link that takes in half of
#: it still leaves that request ``writing``
BOUND = 32768


def test_a_desks_link_takes_in_no_more_than_the_tests_assume(tmp_path):
    desk = Desk(tmp_path)
    try:
        # what Desk puts in the manager's link settings, or else what the manager would use
        factory = desk.pm._link_limits.get("socketpair", make_socketpair)
        taken = link_capacity(factory)
    finally:
        desk.close()
    assert LINK_BYTES // 2 <= taken <= BOUND, (taken, "bytes before the writer waits")


def test_the_link_instrument_goes_red_for_a_link_that_takes_in_more(tmp_path):
    """Negative control: a pair whose buffers are 208 KiB is over the bound, on any kernel."""
    def wide():
        a, b = make_socketpair()
        for s in (a, b):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 212992)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 212992)
        return a, b
    assert link_capacity(wide) > BOUND
