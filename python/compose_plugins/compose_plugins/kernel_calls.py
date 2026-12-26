"""The composebus calls compose_plugins makes on a host's bus that an older composebus lacks, each
with the first release that has it, and the one place a missing call is reported.

compose_plugins pins one composebus (python/compose_plugins/pyproject.toml) but runs on whichever
the host imports. A plug-in that calls a new kernel method through the bus it is given
(``_TrackingBus``) on an older composebus gets :class:`KernelTooOld` at the point of use, naming
the call, the release it needs and the composebus in use, instead of a bare ``AttributeError``.
The same error, by name and wording, as composeio's own (``composeio.kernel_calls``), which
compose_plugins cannot import: its one runtime dependency is composebus.
"""
from __future__ import annotations

import sys
from typing import Any, Callable, Dict

#: ``ComposeIOBus`` method -> the first composebus release that has it.
KERNEL_CALLS: Dict[str, str] = {
    # [REQ-BUS-RECEIPT-SUBSCRIPTION]: the release after the published 0.1.6, which lacks it.
    "subscribe_receipts": "0.1.7",
}


class KernelTooOld(RuntimeError):
    """A plug-in called a ``ComposeIOBus`` method that the composebus in use does not have."""


def kernel_call(bus: Any, name: str) -> Callable[..., Any]:
    """``bus.<name>``, or :class:`KernelTooOld` naming the composebus release that has it."""
    call = getattr(bus, name, None)
    if call is not None:
        return call
    kernel = sys.modules.get("composebus")
    raise KernelTooOld(
        f"compose_plugins needs composebus {KERNEL_CALLS.get(name, '(a newer release)')} or later "
        f"for ComposeIOBus.{name}; the composebus in use is "
        f"{getattr(kernel, '__version__', 'unknown')} at {getattr(kernel, '__file__', 'unknown')}. "
        f"Install the composebus release that compose-plugins pins "
        f"(python/compose_plugins/pyproject.toml).")
