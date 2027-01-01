# composebus

A small message bus for Python programs. One part of a program publishes a value under a name, such as `room/light`, and
every part that subscribed to the name is called when the value changes. No part has to know another. The same bus can link
programs, on one computer or on several.

It needs Python 3.10 or newer and one other package, pydantic. One part is optional: reading a state profile from YAML
(`composebus.rules`, `Profile.from_yaml`) needs PyYAML, installed by `pip install "composebus[rules]"`.

    pip install composebus

## Start

```python
# start.py
from composebus.bus import ComposeIOBus

bus = ComposeIOBus(bus_id="demo")
bus.subscribe("room/light", lambda name, new, old: print(name, "was", old, "and is", new))
bus.start()
bus.publish_state("room/light", "on")
bus.publish_state("room/light", "on")       # no change, so no call
bus.publish_state("room/light", "off")
bus.stop()
```

It prints:

```text
room/light was None and is on
room/light was on and is off
```

## Do something again and again

`composebus.tick` runs a function at an interval. An error in one round is logged, and the next round runs all the same.

```python
# measure.py
import itertools
import threading
from composebus.bus import ComposeIOBus
from composebus.tick import start_tick_thread

bus = ComposeIOBus(bus_id="demo")
bus.subscribe("room/temperature", lambda name, new, old: print(name, "is", new))
bus.start()
stop, readings = threading.Event(), itertools.count(20)     # the readings stand for a sensor

def measure():
    value = next(readings)
    bus.publish_state("room/temperature", value)
    if value == 22:
        stop.set()

start_tick_thread("thermometer", 0.5, measure, stop=stop).join()
bus.stop()
```

It prints:

```text
room/temperature is 20
room/temperature is 21
room/temperature is 22
```

## Link two programs

One program is the hub and listens. The others are edges and connect to it. Save both files, then run
`python hub.py 8765` in one terminal and `python edge.py 8765` in another. Ctrl-C ends each.

```python
# hub.py
import sys
from composebus.bus import ComposeIOBus
from composebus.peer import PeerHub
from composebus.tick import park

bus = ComposeIOBus(bus_id="house")
bus.attach_connector(PeerHub("choose-your-own-token", port=int(sys.argv[1])))

def light_changed(name, new, old):
    print(name, "is", new)
    bus.publish_state("house/mode", "night")

bus.subscribe("kitchen/light", light_changed)
bus.publish_state("house/mode", "evening")
bus.start()
park()                                      # until Ctrl-C
bus.stop()
```

```python
# edge.py
import sys
from composebus.bus import ComposeIOBus
from composebus.peer import PeerLink
from composebus.tick import park

bus = ComposeIOBus(bus_id="kitchen")
link = PeerLink("127.0.0.1", int(sys.argv[1]), ["house/*"], "choose-your-own-token", peer_id="kitchen")
bus.attach_connector(link)
bus.subscribe("house/mode", lambda name, new, old: print(name, "changed to", new))
bus.start()
link.wait_ready()
print("house/mode was", link.resolve_state("house/mode").value)
bus.publish_state("kitchen/light", "on")
park()                                      # until Ctrl-C
bus.stop()
```

The hub prints:

```text
kitchen/light is on
```

The edge prints:

```text
house/mode was evening
house/mode changed to night
```

- **What crosses.** The edge gets the names in its list, here everything under `house/`. Every value that the edge
  publishes goes to the hub. Its events go there only when you name them in `up_patterns`.
- **What stays.** A name that a program declares local on its own bus is not sent to the other program. Declare it before
  its first value: `bus.register_namespace("house/code", "json", scope=Scope.LOCAL)`, with `Scope` from
  `composebus.namespace`.
- **What was there before.** When an edge connects, or connects again, the values that the hub already has are in the link:
  read them with `link.resolve_state(name)`. Only what the hub's program publishes later reaches the edge's own bus and its
  subscribers. What another edge writes is not passed on; it is among the values at the next connection.
- **When the connection breaks,** the edge connects again by itself. A hub program that was restarted doesn't know what the
  edge published before: the edge doesn't send it again by itself. Publish a value again when the hub must have it.
- **Versions.** Both programs need composebus 0.1.6 or newer.

### What is safe to open, and what is not

A hub listens on its own computer only, until you give it an address: `PeerHub(token, host="0.0.0.0", port=8765)` opens it
to every computer that can reach it, and a warning in the log says so. Do that only on a network you trust.

- **Set a token.** Without one, anybody who can reach the hub can join it. Whoever joins can read every name on the hub's
  bus, except those that you declared local or remote there, and can write every name, also those. To let a linked program
  switch a real device only with your permission, use `ActuationGuard`.
  `ActuationGuard` takes input that a component puts on the bus with a plain publish call as the host's own: frames
  from the clients of composeio's WebSocket connector (`WSPeer`), a call of the MCP endpoint of a ComposeServer, and
  what a `ComposeApp` crossover forwards from its other bus drive a protected name without any `actuation_allow` entry.
  This hub's edges are not such clients, although they connect by WebSocket too: the hub's table judges their frames on
  the hub's bus. The guard judges only input that entered through a transport (by that transport's table), through a
  gateway, or with the old relayed mark.
- **Nothing is encrypted.** The token, too, crosses the network readable.
- **The number of connections has no limit.**
- **There is no heartbeat.** When an edge vanishes without closing its connection (a pulled cable, a lost power supply), the
  hub notices only when the system ends the connection.
- **Watch the memory of the hub program.** What waits for an edge that is connected but has stopped reading, because its
  program hangs for instance, is kept in memory without a limit. The sign: the hub program's memory goes on growing while
  one edge is connected but takes nothing. (A healthy hub grows too after its start, but levels off.) The remedy: end or
  restart that edge's program. When its connection ends, the hub drops what waited. The growth stops, and within about half
  a minute most of that memory is free again, though `ps` may go on showing the higher number. The hub can go on running.
  When the edge connects again it finds the values of that moment. The events that waited are lost.

## What changed in 0.1.7

- `ComposeIOBus.subscribe_receipts(name, callback)` calls `callback(message)` for a state receipt on the exact name, also
  when the value equals the last one. `subscribe_receipts` hears a STATE in these cases, each covered by a test:
  - a local `ComposeIOBus.publish_state` (`tests/test_subscribe_receipts.py::test_every_receipt_local_and_delivered_and_subscribe_stays_on_change`);
  - a transport delivery that carries no `delivered_for` mark, to a connector attached before the subscription (the same test, and
    `tests/test_delivered_for.py::test_a_copy_with_no_marks_goes_to_everyone_as_before`);
  - a transport delivery for the exact name from a transport that marks its copies, to a connector attached before the
    subscription (`tests/test_delivered_for.py::test_one_copy_per_subscription_reaches_each_subscriber_once`).

  It is known not to hear: `ComposeIOBus.forward()`; the `composebus.peer` module's `CriticalAckOrigin.publish_critical`
  and its retries; a copy that a marking transport sends for a pattern when the connector was attached after the
  subscription; a STATE for a name whose change subscriber raises.

  Other paths are not specified in 0.1.7; a later release delivers receipts from one place.
- A pattern subscriber is called once for each publish meant for it, where the transport says which subscriptions a copy is
  for, and is given the value it last saw as `old`, so a change reaches it as (new, old), never as (new, new).
- `subscribe`, `subscribe_receipts` and `subscribe_pattern` return False: a subscriber that joins a name the bus already
  subscribes is handed no value at the join; read `get_state` for the current one.
- The kernel half of the media lane is new: `composebus.media` (the frame header, the lane and its in-process form) and
  a `media_bytes_per_s` field on `LinkDeclaration`.

**Before you upgrade,** read "What can break you" in the
[changelog](https://github.com/BurnettZone/composeio/blob/main/python/composebus/CHANGELOG.md). Each version has its part
there.

## Read more

- In Python: `help(composebus.bus.ComposeIOBus)`, `help(composebus.peer)` and `help(composebus.tick)`, each after its import.
- The [source and the tests](https://github.com/BurnettZone/composeio/tree/main/python/composebus). The bus is the core of
  [ComposeIO](https://github.com/BurnettZone/composeio), and works without it.
- MIT licence.
