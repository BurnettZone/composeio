"""Stub transports and helpers for the composebus 0.1.6 kernel acceptance tests.

CMP-COMPOSEBUS-KERNEL. These are the minimal in-memory test transports the
scenarios define. They import composebus only. None of them is a bridge, a
peer link or a composeio transport.

What the stubs do, as the scenarios state it:
  * they hold the callbacks the bus registers with ``subscribe_all``, and
    ``deliver(msg)`` hands msg to the bus as an arriving message;
  * ``send`` only records what the bus sends through them.
"""

from composebus.transport import Transport


class StubTransport(Transport):
    """A minimal external connector.

    Built with no ``transport_id``, it takes the base default (the ``kind``
    class attribute). It writes no arrived_via and does not override
    ``allows``, so it keeps the base ``Transport.allows``.

    ASSUMPTION (not named in the specs): the composebus Transport base
    takes an optional keyword ``transport_id`` in its constructor, which the
    REQ-TRANSPORT-ID statement implies ("unless the constructor sets one").
    The stubs pass it by that keyword name.
    """

    def __init__(self, transport_id=None):
        self.sent = []
        self.started = False
        self._subscribers = []
        if transport_id is None:
            super().__init__()
        else:
            super().__init__(transport_id=transport_id)

    def send(self, message):
        self.sent.append(message)

    def subscribe(self, namespace, callback):
        pass

    def subscribe_all(self, callback):
        self._subscribers.append(callback)

    def unsubscribe(self, namespace, callback):
        pass

    def start(self):
        self.started = True

    def stop(self):
        self.started = False

    @property
    def is_connected(self) -> bool:
        return self.started

    def deliver(self, message):
        """Hand a message to the bus as one arriving on this transport."""
        for cb in list(self._subscribers):
            cb(message)


class PlainStub(StubTransport):
    """Sets no kind and no id: its transport_id is the base kind, ``transport``."""


class KindStub(StubTransport):
    """Sets ``kind = "stub"``: its default transport_id is ``stub``."""

    kind = "stub"


class OddStub(KindStub):
    """Its transport_id property reads ``x:y``, which contains a colon."""

    @property
    def transport_id(self) -> str:
        return "x:y"


class StampingStub(StubTransport):
    """Writes ``stamp`` into arrived_via on every message it delivers.

    The scenario's stub writes ``can:7`` on what it delivers under the id
    ``mqtt``; the bus must overwrite the transport part and keep the detail.
    """

    def __init__(self, transport_id, stamp):
        super().__init__(transport_id=transport_id)
        self._stamp = stamp

    def deliver(self, message):
        message.arrived_via = self._stamp
        super().deliver(message)


class EdgeStub(StubTransport):
    """The ``edge`` transport of the registry scenario.

    ``allows`` is True for throttle/left only. ``on_attach`` records each bus it
    is given and the snapshot ``bus.attachments()`` it reads there.
    """

    def __init__(self, transport_id="edge"):
        super().__init__(transport_id=transport_id)
        self.attach_records = []

    def allows(self, name, peer_id=None) -> bool:
        return name == "throttle/left"

    def on_attach(self, bus):
        self.attach_records.append((bus, bus.attachments()))


class Monitor:
    """A bus-level monitor: records every BusMessage the bus notifies."""

    def __init__(self, bus):
        self.seen = []
        bus.on_message(self.seen.append)


def bus_time(bus) -> float:
    """The bus time (the `_bus/time` base) of ``bus``.

    ASSUMPTION: the specs name no accessor for the
    bus time. 0.1.5 keeps it in the private attribute ``bus._bus_time``, set at
    construction and advanced only by the time plugin. The tests read that
    attribute here, and nowhere else.
    """
    return bus._bus_time


def same_fields(actual, expected, skip=()):
    """Assert that every BusMessage dataclass field, except ``skip``, is equal."""
    import dataclasses

    from composebus.transport import BusMessage

    for f in dataclasses.fields(BusMessage):
        if f.name in skip:
            continue
        assert getattr(actual, f.name) == getattr(expected, f.name), f.name
