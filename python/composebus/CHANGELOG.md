# composebus changelog

## 0.1.5 (Unreleased)

Five fixes travel together in this release. Three are in this package (below). Two are in composeio and its services, and
need nothing from you beyond this kernel: a ComposeApp crossover now forwards every state receipt and not only a change,
and a periodic source keeps going after one failed tick and says so as state (both in `python/CHANGELOG.md`).

**This release contains one refusal.** `subscribe` and `subscribe_events` raise `ValueError` for a name with a `*`, a `#` or
a `+` in it (second change below). The other two add names and fields (`declare_command`, `Namespace.command`, `BusMessage.retain`,
`Transport.do_not_retain`, `Transport.echoes_own_sends`, `ComposeIOBus.self_echo_early_evictions`) and change what a bus
does only for a declared command (first change) or for a transport that echoes its own sends (third).

The periodic-source fix (`python/CHANGELOG.md`) reaches this package once: the shared clock thread, `BusClock`, now survives a
failure of its own loop (the due times and the sleep; a failing subscriber callback was already survived). The failure is
logged (the first with its traceback, then at 2, 4, 8 ... in a row), the next round runs, and `BusClock.loop_failures` and
`BusClock.last_loop_error` (the exception type name) say so as state. Before this, such a failure ended the clock thread, and
with it `_bus/time` and every heartbeat.

### 1. A command is never retained, and a retained copy of one is never acted on

`ComposeIOBus.declare_command(name)` and `Namespace.command` declare an instruction to act, not a fact to know. Before this, a command published as a STATE value
was kept by the broker, and every later subscriber (a service after its restart) and every reconnect of the publisher
handed it over again as a new message, so the last command ran twice.

- The bus stamps `BusMessage.retain = False` (a new field, default `True`, never serialised) on every message of a
  command namespace, in the one place every outgoing message passes (`_send_message`), for every connector. A transport
  keeps no retained copy and no reconnect re-assert copy of it. `MQTTTransport` does.
- A STATE delivery flagged `retained` on a command namespace is dropped before any subscriber and counted in
  `Namespace.retained_dropped`, in the one place every incoming message passes, whichever transport delivered it. One
  warning for the first drop on a namespace.
- A message that a sender REPLAYS says so: `BusMessage.from_json` reads an optional `"retained"` key into the receive-side `retained` field (`to_json` still never writes it), so the WebSocket connector's replay reaches a declaring bus as a retained copy and is dropped by the same one place. The CAN bridge and the peer hub's hello index cannot carry the flag and keep their own closure.
- `Transport.do_not_retain(namespace)` (new, default: nothing) tells a transport the namespace is a command, so one that
  kept a last value for replay (the MQTT re-assert cache, the CAN bridge's re-broadcast)
  forgets it, also when the declaration comes after the first publish.
- `Namespace.to_dict()` adds `"command": true` for a command namespace only.
- Declare a command BEFORE you subscribe to it: a consumer that subscribes first is handed the retained copy before it
  declares.
- A copy the broker already holds is not removed by this (a publish with retain off never clears one); the receiver's
  drop is what protects against it.
- No change to `register_namespace` or `ensure_namespace` (their argument lists are the same).

A caller that uses `declare_command` needs composebus 0.1.5; composeio and compose-plugins pin it.

### 2. An exact subscribe call that is handed a pattern now raises

`subscribe("a/*", cb)` and `subscribe_events("a/*", cb)`
accepted the name, made a namespace literally called `a/*`, and never called back: nothing was ever delivered and
nothing said so. The same held for the MQTT wildcards: `subscribe("a/+", cb)` and `subscribe("a/#", cb)` were accepted and
never delivered. Any name with a `*`, a `#` or a `+` in it now raises `ValueError` at the call, before a namespace or a
transport subscription is made, and the message names `subscribe_pattern`. `Module.subscribe` and the plug-in bus proxy go
through these calls and raise the same way.

**If you call `subscribe` or `subscribe_events`:** a name without a `*`, `#` or `+` is accepted as before. If your code
passed a name with one, that subscription never delivered; change it to `subscribe_pattern("a/*", cb)` (states only, called
on every publish, the matching namespace is passed to the callback).

What did not change, and is now written down (spec 21, `CXC-PS-DELIVERY`): an exact subscribe is called only when the value
changed; `subscribe_pattern("a/*")` is called on every receipt, equal or not; events and log entries reach only
`subscribe_events` of that exact name and `on_message`, never a pattern; `subscribe_pattern("a/x")` with no glob keeps the
on-change behaviour of an exact name.

### 3. A bus no longer re-dispatches its own old sends as new ones

A bus that publishes a namespace it also imports got its
own sends back from a broadcast transport, and remembered only the last 512 of them to recognise the echoes. A burst of
more than 512 sends outran that memory; the echoes of the early sends were then dispatched as peer messages, after the
bus's own newer state, and the state ended on an old value (1100 sends over MQTT, final state 587). Two changes:

- `Transport.echoes_own_sends` (new, default `True`). A transport that guarantees it never hands a bus's own sends back
  sets it `False`, and the bus then keeps no memory of what it sent through that transport. `MQTTTransport` does (the
  MQTT 5 `noLocal` subscription option, now on by default; see the composeio changelog).
- For a transport that still echoes, the memory is bounded by age (`ComposeIOBus.SELF_ECHO_WINDOW_S`, 30 s) with a hard
  cap (`SELF_ECHO_MEMORY`, 16384; about 4.6 MB at the cap), not by a count of 512. Its two limits are stated: an echo
  later than the window is not recognised, and for a state it can then write an older value over a newer one; a record
  the cap evicts while it is still younger than the window is counted in `ComposeIOBus.self_echo_early_evictions` and
  logged on `composeio.bus`, at most once a minute.

## 0.1.4 (2026-12-05)

One fix, in the process clock (`composebus.bus_clock`). No existing name, argument or message changes.

**The clock no longer stops when the computer's time is set.** The clock decided on the wall time which subscriber was
due. When the wall time was set back (by a time server, by hand), nothing was called for as long as it had been set
back: no `_bus/time`, no heartbeat, no countdown. Set back five minutes meant five minutes of silence, and every node
looked dead to its peers. Set forward, everything was called at once. The clock now times every subscriber on the steady
clock (`time.monotonic()`), which nobody can set.

What stays as it was: a subscriber is handed the wall time (`time.time()`), `_bus/time` carries whole UNIX seconds of
the wall clock on the same topic at the same cadence, a subscriber's first call comes with the first tick after it is
attached, and a callback that raises is called again one interval later.

**If you read `_bus/time`:**

- Its values can repeat or go down when the computer's time is set back, while the ticks go on. They stay below the
  highest one you have seen until the wall clock has caught up: after five minutes back, for five minutes. When the time
  is set forward they jump up. So do not measure an interval with these values; use a steady clock of your own. If you
  compare them, decide what happens when one is lower than the last. The remaining time of a countdown moves with them.
- A tick that arrives no longer shows that the values go up. Before, the ticks stopped until they could.

**If you attach a callback to the clock:**

- A callback that takes longer than its interval runs again after about 10 ms. The interval counts from the start of a
  call, and no longer from its end, so a slow callback runs more often than before and is busy for more of the time. One that takes 1.5 s at an interval of 1 s is now busy nearly all the time; before, it was 60 %.
- A callback that takes longer than the finest interval on the clock is named in a warning on the logger
  `composeio.bus_clock`, with the time it took, at most once a minute for each subscriber. One thread still calls all
  subscribers in turn, so a slow one makes the others late.
- Each subscriber keeps its own period. Before, a period was rounded up to a multiple of the finest one: 30 s beside
  20 s came every 40 s. Periods also drift less, and two subscribers with different intervals no longer always fall in
  the same tick.
- `attach()` wakes the clock, so a new subscriber no longer waits for the end of a longer sleep. A subscriber alone on
  the clock gets its first call after one interval. (Before, it came within a second if the clock's thread was already
  running with nothing attached.)
- After a pause (the computer slept, a callback hung) each subscriber is called once and goes on from there. Where the
  steady clock stands still while the computer sleeps, as on macOS and Linux, the pending call comes after the rest of
  its interval. Before, it came at once.
- An interval must be a finite number above zero. Anything else, such as `.nan` or `.inf` in a YAML file, raises
  `ValueError` where the namespace declares it and in `attach()`. Before, "not a number" and infinity were accepted.
- `BusClock.period` is still the finest interval, but the thread now sleeps until the next subscriber is due.

**If your tests drive the clock by hand:**

- `tick_once(now=T)` means what it meant: `T` is handed over as it is, and a subscriber is due when `T` is at least one
  interval past the value it was last handed. After the wall time was set back, that last value can be a lower one than
  before, because the thread went on. `tick_once()` without `now` goes by the steady clock. A `now` that is "not a
  number" raises `ValueError`.
- `tick_once(now=T)` with a `T` far in the past, on a clock whose thread runs, is followed by one more call from the
  thread at once. Before, that call came with the thread's next tick.
- A `BusClock` takes `time.time` and `time.monotonic` when it is built. A test that replaces `time.time` must do so
  before that.

On Linux with a C library older than glibc 2.30, Python itself can time a sleep on the wall clock. There, setting the
time back can still lengthen the one sleep that the clock is in.

## 0.1.3 (2026-11-30)

Minor, additive: two options on existing kernel plug-ins. A bus built without either option behaves exactly as in 0.1.2.

- `ComposeIOBus(default_plugins=...)` chooses which of the five default plug-ins a bus installs (`state_manager`,
  `discovery`, `time`, `liveness`, `log`; the tuple is `composebus.bus.DEFAULT_PLUGINS`). The default, `None`, installs
  all five. A client bus that shares a broker with a bus master can leave out `time`, so it does not add a second
  `_bus/time` publisher, and still beat. An unknown name raises `ValueError`. On a bus without a plug-in, that plug-in's
  delegating methods (`add_binding`, `publish_log`, `publish_heartbeat`) raise a `RuntimeError` naming it.
- Proxy heartbeats. `bus.beat_for(node_id, started_at=None)` makes the liveness plug-in beat on behalf of `node_id` on
  every heartbeat tick, in the same wire shape as the bus's own beat (namespace `_bus/heartbeat`, type heartbeat,
  envelope `src` and `val.node` both `node_id`, `val.interval_s` the declared cadence, `val.uptime_s` since
  `started_at`). `bus.stop_beat_for(node_id)` stops it; receivers then mark the node silent after 3 intervals.
  `bus.publish_heartbeat(node=...)` sends one beat for a given id. `beat_for` refuses the bus's own id.
- Do-not-hold mark. `BusMessage.hold` (default `True`, not serialised) and the namespace declaration
  `register_namespace(..., hold=False)` / `Namespace.hold` mark a periodic message that is worthless once stale. The bus
  stamps the declaration onto each outgoing message, and a transport with a hold queue drops such a message while its
  link is down instead of flushing it late. `_bus/heartbeat` and `_bus/time` now declare `hold=False`: a heartbeat held
  through a link drop was aged from its arrival, so a node removed with `stop_beat_for` during the drop read alive for up
  to 3 more intervals. `hold=False` is refused on a `quiet_by_construction` namespace.

## 0.1.2

0.1.2: replace device identifiers in a source comment with documentation-range placeholders; no code change.

## 0.1.1

Fix lost messages under concurrent publish (unlocked `_emitted_fingerprints` trim); no API change.

When several threads called `publish_state` (or any `publish_*`) on one bus with a global or remote connector, the
self-echo memory was trimmed without a lock. Two threads could delete the same oldest entry (`KeyError`), or one could
iterate while another inserted (`RuntimeError`). The exception left `publish_*` after the local state update and
before the connector send, so that message never reached the transport. The memory is now guarded by a lock.

## 0.1.0

First release: the ComposeBus kernel as a standalone package.
