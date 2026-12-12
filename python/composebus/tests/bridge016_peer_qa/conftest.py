"""Regression tests for the peer transport (composebus 0.1.6): the cases an independent review
of the build added, and the rules settled after it (a hub with several edges, a far fault, a
raising actuation table, the receive-size limit).

They reuse the acceptance tests' helpers (peer_support, in the sibling bridge016_peer folder),
read-only. These tests are not acceptance tests: they may change with the code they pin.
"""

import os
import pathlib
import sys

os.environ["COMPOSEIO_OVERLAY_ENV"] = "none"  # no test reads a developer's live host overlay

_HELPERS = str(pathlib.Path(__file__).resolve().parent.parent / "bridge016_peer")
if _HELPERS not in sys.path:
    sys.path.insert(0, _HELPERS)

import pytest  # noqa: E402

from peer_support import Lab  # noqa: E402


@pytest.fixture
def lab():
    made = Lab()
    yield made
    made.close()
