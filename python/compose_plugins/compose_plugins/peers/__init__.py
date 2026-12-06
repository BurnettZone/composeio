"""Notices on the bus: an Emitter says what is pending, a Collector tells each item once.

To write an Emitter, set ``name`` and ``kind`` and write two methods. ``audiences`` gives every
audience that is served now, also one with nothing pending. ``snapshot`` gives all that is pending
for one of them, and raises when the source can't be read. The class repeats the whole state every
``period_s`` seconds, so nothing is lost when a listener starts late.

To write a Collector, list in ``accepts`` the names to hear and write ``deliver``. It passes a
Digest on, quickly, and returns True when it was taken. Answer later for its ticket: ``confirmed``
when the receiver has it, ``failed`` when not, ``held`` while it still waits there. A Watchdog is
a Collector that reports an emitter in ``expects`` that has gone offline.

Both run in a thread of their own after ``start()``. Here a made-up clock drives them instead:

>>> from datetime import datetime, timezone
>>> from composebus.bus import ComposeIOBus
>>> from compose_plugins.peers import Collector, Emitter, Item, MemoryStore, State, format_line
>>> noon = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
>>> class Mail(Emitter):
...     name = kind = "mail"
...     def audiences(self):
...         return ["agent-a"]
...     def snapshot(self, audience):
...         return State((Item("m1", since=noon, when="now", text="Disk full"),), "1 mail")
>>> class Printer(Collector):
...     accepts = ("notice/agent-a/*",)
...     def deliver(self, digest):
...         print(digest.audience, "has", format_line(digest))
...         return self.confirmed(digest.ticket)
>>> bus = ComposeIOBus()
>>> mail, printer = Mail(bus), Printer(bus, store=MemoryStore())
>>> for one in (printer, mail):
...     one.start(worker=False)
>>> mail.step(0.0, noon)
1
>>> printer.step(0.0, noon)
agent-a has 1 mail
1
>>> mail.stop(noon)
>>> printer.stop()
"""
from .collector import Collector
from .emitter import Emitter
from .frame import Condition, Digest, Item, Part, State, View, format_line
from .store import FileStore, MemoryStore, Store
from .watchdog import Watchdog

__all__ = ["Collector", "Condition", "Digest", "Emitter", "FileStore", "Item", "MemoryStore",
           "Part", "State", "Store", "View", "Watchdog", "format_line"]
