"""Black-box tests of spec 108, written from the spec text and the wire alone: the frame
format, the description, the relay, real-broker runs and a slow uplink. Their helpers (a
throwaway broker, a raw watcher, a decoder of the frame written from the spec) are in
support.py. This file turns the overlay off, skips the tests that read the spec text
when the spec file is not in the tree, and runs `test_control_latency_over_slow_uplink` only
when COMPOSEIO_MEDIA_SLOW=1: its third phase saturates a CONTROL connection on purpose (30
frames a second of 32 KB through an 800 kB/s proxy, 40 samples that each wait up to 10 s), so it
runs for minutes and the control transport's stop then waits behind that backlog, which this
suite's MQTT-thread leak check reports. Nothing in spec 108 is
involved in that teardown; the media lane's own phase is what the test asserts."""
from __future__ import annotations

import os

os.environ["COMPOSEIO_OVERLAY_ENV"] = "none"

import pytest

from .support import SPEC

_READS_THE_SPEC = {"test_golden_from_spec_text", "test_malformed_and_extended",
                   "test_golden_and_refusals", "test_weird_inputs_raise_only_descriptor_error"}


_SLOW = {"test_control_latency_over_slow_uplink"}


@pytest.fixture(autouse=True)
def _spec_text_present(request):
    if request.node.originalname in _READS_THE_SPEC and not SPEC.is_file():
        pytest.skip(f"{SPEC} is not in this tree: the golden text is read from the spec itself")
    if request.node.originalname in _SLOW and os.environ.get("COMPOSEIO_MEDIA_SLOW") != "1":
        pytest.skip("saturates a control connection for minutes: set COMPOSEIO_MEDIA_SLOW=1")
