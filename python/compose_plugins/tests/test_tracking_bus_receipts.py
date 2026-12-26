"""`stop` removes a plug-in's receipt subscription ([SPEC:CXC-INTENT-DELIVERY]).

`InprocessPlugin` promises that `stop` removes every subscription the instance made: its
`_TrackingBus` records each one and `unsubscribe_all` takes it away. `subscribe_receipts` went
through `__getattr__`, so it was never recorded and its callback outlived the plug-in. Each test
has its control: the callback fires before `stop`.
"""
from __future__ import annotations

from composebus.bus import ComposeIOBus

from compose_plugins.runner import InprocessPlugin, _TrackingBus

NAME = "q/receipt"


class _Receiver:
    """A minimal in-process plug-in: one receipt subscription and one ordinary one."""

    def __init__(self, config=None):
        self.receipts: list = []
        self.changes: list = []

    def start(self, bus):
        bus.subscribe_receipts(NAME, lambda m: self.receipts.append(m.value))
        bus.subscribe(NAME, lambda ns, new, old=None: self.changes.append(new))

    def stop(self):
        pass


def test_tracking_bus_removes_a_receipt_subscription():
    bus = ComposeIOBus("host")
    view = _TrackingBus(bus)
    got: list = []
    view.subscribe_receipts(NAME, lambda m: got.append(m.value))
    bus.publish_state(NAME, 1, source="s")
    assert got == [1]                                  # control: it is live before stop
    view.unsubscribe_all()
    bus.publish_state(NAME, 1, source="s")
    bus.publish_state(NAME, 2, source="s")
    assert got == [1], f"the receipt callback fired after unsubscribe_all: {got}"


def test_a_stopped_plugin_gets_no_receipt():
    bus = ComposeIOBus("host")
    statuses: list = []
    plug = InprocessPlugin(_Receiver, None, bus, statuses.append, poll_s=60.0)
    plug.start()
    inst = plug.instance
    bus.publish_state(NAME, 7, source="s")
    bus.publish_state(NAME, 7, source="s")
    assert inst.receipts == [7, 7] and inst.changes == [7]   # control: both are live
    plug.stop()
    bus.publish_state(NAME, 7, source="s")
    bus.publish_state(NAME, 8, source="s")
    assert inst.changes == [7]                               # control: subscribe was removed
    assert inst.receipts == [7, 7], f"a receipt reached a stopped plug-in: {inst.receipts}"
    assert statuses[-1] == "stopped"


def test_the_bus_removes_one_receipt_callback_and_keeps_the_others():
    bus = ComposeIOBus("host")
    a: list = []
    b: list = []
    ca = a.append
    bus.subscribe_receipts(NAME, ca)
    bus.subscribe_receipts(NAME, b.append)
    bus.unsubscribe_receipts(NAME, ca)
    bus.unsubscribe_receipts(NAME, ca)                       # a second removal is a no-op
    bus.unsubscribe_receipts("q/never", ca)                  # so is an unknown name
    bus.publish_state(NAME, 3, source="s")
    assert a == [] and [m.value for m in b] == [3]


class _OldKernelBus(ComposeIOBus):
    """A host bus whose composebus predates `subscribe_receipts` (as PyPI's 0.1.6 does)."""

    @property
    def subscribe_receipts(self):
        raise AttributeError("subscribe_receipts")


def test_a_plugin_on_a_composebus_without_the_call_gets_kernel_too_old_naming_the_release():
    """The plug-in's call says which composebus it needs, at the point of use, and records nothing.
    Control: the same call through a bus that has it subscribes."""
    from compose_plugins.kernel_calls import KernelTooOld
    tracked = _TrackingBus(_OldKernelBus("old-kernel"))
    try:
        tracked.subscribe_receipts(NAME, lambda m: None)
    except KernelTooOld as e:
        text = str(e)
    else:
        raise AssertionError("no KernelTooOld from a composebus without subscribe_receipts")
    assert "composebus 0.1.7 or later" in text and "ComposeIOBus.subscribe_receipts" in text, text
    assert tracked._subs == [], "a call that failed was recorded"
    tracked.unsubscribe_all()                                # still clean
    good = _TrackingBus(ComposeIOBus("new-kernel"))
    good.subscribe_receipts(NAME, lambda m: None)
    assert [kind for kind, _, _ in good._subs] == ["receipt"]
