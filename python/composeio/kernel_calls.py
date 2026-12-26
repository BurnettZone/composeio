"""The composebus calls composeio makes that an older composebus lacks, each with the first release
that has it, and the one place a missing call is reported ([SPEC:CXC-INTENT-DELIVERY]).

composeio pins one composebus (python/pyproject.toml) but runs against whichever is importable, and
an installed one wins over the source tree (``composeio._seat_composebus``). So a composeio that
calls a new kernel method meets, on some machine, a composebus without it. ``kernel_call`` turns
that into :class:`KernelTooOld`, naming the call, the release it needs and the composebus in use,
at the point of use, instead of a bare ``AttributeError`` from deep inside a scene build.

python/tests/test_composebus_pin_has_kernel_calls.py checks every entry of ``KERNEL_CALLS`` against
the composebus composeio pins, and that it honours every mark in ``KERNEL_MARKS``. Add a row here
when composeio starts calling a new kernel method or setting a new mark.
"""
from __future__ import annotations

import sys
from typing import Any, Callable, Dict

#: ``ComposeIOBus`` method -> the first composebus release that has it.
KERNEL_CALLS: Dict[str, str] = {
    # [REQ-BUS-RECEIPT-SUBSCRIPTION]: the release after the published 0.1.6, which lacks it.
    "subscribe_receipts": "0.1.7",
}


#: ``BusMessage`` delivery mark composeio's MQTT transport sets -> the first composebus release whose
#: bus honours it. A composebus that ignores them hands each overlapping subscription's subscribers
#: every copy the broker sends (on 0.1.6, one publish over two overlapping patterns is two calls each).
KERNEL_MARKS: Dict[str, str] = {
    "delivered_for": "0.1.7",
    "for_bus": "0.1.7",
}


class KernelTooOld(RuntimeError):
    """composeio called a ``ComposeIOBus`` method that the composebus in use does not have."""


def kernel_call(bus: Any, name: str) -> Callable[..., Any]:
    """``bus.<name>``, or :class:`KernelTooOld` naming the composebus release that has it."""
    call = getattr(bus, name, None)
    if call is not None:
        return call
    kernel = sys.modules.get("composebus")
    raise KernelTooOld(
        f"composeio needs composebus {KERNEL_CALLS.get(name, '(a newer release)')} or later for "
        f"ComposeIOBus.{name}; the composebus in use is "
        f"{getattr(kernel, '__version__', 'unknown')} at {getattr(kernel, '__file__', 'unknown')}. "
        f"Install the composebus release that composeio pins (python/pyproject.toml).")
