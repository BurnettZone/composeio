"""Regression tests for the peer transport (composebus 0.1.6) that need composeio: the
composeio side of the move, and a real 0.1.5 peer against a 0.1.6 one. They come from an
independent review of the build, and reuse the composebus acceptance tests' helpers
(python/composebus/tests/bridge016_peer/peer_support.py), read-only.
"""

import os
import pathlib
import sys

os.environ["COMPOSEIO_OVERLAY_ENV"] = "none"  # no test reads a developer's live host overlay

_HELPERS = str(pathlib.Path(__file__).resolve().parents[2]
               / "composebus" / "tests" / "bridge016_peer")
if _HELPERS not in sys.path:
    sys.path.insert(0, _HELPERS)

import pytest  # noqa: E402

from peer_support import Lab  # noqa: E402


@pytest.fixture
def lab():
    made = Lab()
    yield made
    made.close()
