# composebus changelog

## 0.1.8 (2027-01-01)

Three changes: a command can be declared to keep no value after a publish (compose-plugins' request and reply, contract 0.7, needs it); `composebus.rules`, the state-profile rule library (optional extra `composebus[rules]`); and a connector attached after an exact subscription is now told that name.
compose-plugins and composeio pin `composebus==0.1.8`.

**Added.**
- **`declare_command(name, ..., keeps_value=False)`**: a command whose values are handed to its subscribers, after
  which the namespace holds no value (`get_state` reads None) and a subscriber that comes later, exact or pattern, is
  given none of them. The known exception: the bus's `message_log` (its last 1,000 messages, a public property) still
  holds the values; on a compose-plugins host it holds each request with its payload, `stamped_by` and `reply_to`.
  Only False can be declared, and like `command` it is never taken back; every other namespace is as before. For
  compose-plugins' request and reply (contract 0.7), whose request and reply namespaces are commands that must never
  be given to a subscriber that comes later. What the tests hold (`tests/test_command_keeps_no_value.py`), for
  publishes made one after another, none from inside a subscriber and none from another thread during a publish, on a
  namespace that `declare_command` creates (json engine): each value published, the same one twice included, is
  handed to the exact, pattern and `on_message` subscribers, and after it the namespace holds no value (`get_state`
  reads None) and an exact subscriber's `old` is the default (None) (`test_a_command_that_keeps_no_value`); a
  subscriber that comes later, exact or pattern, is given nothing when it subscribes and None as `old` at the next
  publish, a check that goes red on a name that keeps its value
  (`test_a_subscriber_that_comes_later_is_given_none_of_them` and its control); when an exact subscriber raises, the
  raise reaches the publisher and the rest of that publish is not run, as for any namespace, and the namespace still
  holds no value (`test_an_exact_subscriber_that_raises_leaves_no_value`). Known exceptions, measured and not tested:
  - publishing the value None, the engine's default, calls the pattern and `on_message` subscribers but no exact
    subscriber (None equals the default it replaces). On a namespace registered first with another engine (below),
    publishing a value equal to that engine's default does the same (`binary`: `'off'`, a continuous engine: `0`);
  - the value is held while the subscribers of its publish run. A subscriber that publishes another value on the same
    name hands an exact subscriber the first value as `old`; one that publishes an equal value calls no exact
    subscriber a second time;
  - meanwhile a reader on another thread reads the value with `get_state`, and an equal value that another thread
    publishes calls no exact subscriber;
  - after `UNKNOWN` is published, `get_state` reads UNKNOWN until the next publish;
  - a namespace registered first with another engine is reset to that engine's default, not None (`binary`: `'off'`);
  - a critical write (`CriticalAckOrigin.publish_critical`, `stamp_and_send_critical`) is sent again at each retry, and
    each send, retries included, reaches an exact subscriber as a new value, on the sender and on the receiver: an exact
    subscriber that actuates acts once per send or retry. A name that drives an actuator should not be declared
    `keeps_value=False`;
  - over MQTT, "once per send or retry" on the receiver holds on a broker that offers subscription identifiers
    (mosquitto does). On a broker that offers none, every copy is for every subscription (composeio's documented
    fallback), so where the receiver's subscriptions overlap the name (an exact name beside a pattern over it, or
    `*`) its exact subscriber is called once per matching subscription for each send or retry.

  Other cases are not specified.
- `composebus.rules`, the state-profile rule library (SPEC:BUS-RULE-GRAMMAR revision 2.19): one class per rule kind
  (`Cases`, `AllOf`, `AnyOf`, `NoneOf`, `WorstOf`, `CountOf`, `StateMachine` with the latch and the ladder as its short
  forms, `HeldFor`, `CountWithin`, `Timetable`), with `Fact`, `Emit`, `Override` and `Profile`.
  `Profile.from_yaml(text)` reads a profile with the YAML 1.2 core schema; `evaluate(inputs, now, *, first_wait,
  watching, time_trusted)` returns `Change(name, value, kind, scope)` (scope is `"local"` for the `_why` and `_detail` of a fact with `explain: local`) on the caller's clock, with no bus, no engine and no
  clock read; `save_state()` / `restore_state()` carry every timer, phase, count, override and recency time, across versions of
  one profile id too: a fact whose definition is unchanged carries on and a new or changed one starts fresh.
  `Profile.from_yaml` needs PyYAML, the optional extra `composebus[rules]`, and imports it when it is first called;
  without it the call raises ImportError naming the extra. Nothing else in the package needs it.

**Changed.**
- **A connector attached after an exact subscription is told the name.** `attach_connector` (and every connector-list
  change) calls a new external connector's `subscribe` for each exact name that has a change, event or receipt
  subscriber, as 0.1.7 does for patterns. A transport that routes each copy to the subscriptions it was sent for (MQTT
  5) sends a name it was never asked for no copy of its own, so before this an exact subscriber made before the attach
  was called over that connector by a pattern's copy at best, and on a `keeps_value=False` name by none. So a late
  connector now asks its broker for those names too, and the broker sends it their retained values, as it does a
  connector attached first. `subscribe_receipts` now hears a copy for the exact name over a connector attached after
  the call, which 0.1.7 listed as known not to be heard (`tests/test_late_connector_is_told_the_subscriptions.py`;
  over a real broker, composeio's `tests/test_mqtt_late_connector_hears_exact_names.py`).

## 0.1.7 (December 2026)

Instruction receipts and one delivery per subscription ([SPEC:CXC-INTENT-DELIVERY]). composeio and
compose-plugins pin `composebus==0.1.7`: both call `subscribe_receipts`, which 0.1.6 lacks, and composeio's MQTT
transport sets the delivery marks below, which 0.1.6 ignores (there two overlapping patterns each get a publish twice).

**What can break you.**
- **A pattern subscriber is called once per copy meant for it, with the value it last saw as `old`.** Where a
  transport sets `delivered_for`, a pattern subscriber gets only the copies for its own subscription; when another
  subscription's copy of the publish set the name first, the subscriber is still given the value from before it as
  `old`, so a change reaches it as (new, old), never (new, new). `unsubscribe_pattern` tells no transport, as in 0.1.6.
- **A later subscriber is handed nothing at the join, as in 0.1.6.** `subscribe`, `subscribe_receipts` and
  `subscribe_pattern` hand a subscriber that joins a name or pattern the bus already subscribes no value: it gets the
  deliveries from its subscription on. A caller that wants the current value reads `get_state`. Handing a later
  subscriber the far side's stored value is left to a later release.
- **A connector attached after a pattern subscription is told it.** `attach_connector` (and every connector-list
  change) calls a new external connector's `subscribe_pattern` for each pattern subscription the bus holds: a
  transport that sets `delivered_for` sends a pattern it was never asked for no copy at all.
- **`BusMessage` has two more fields, `delivered_for` and `for_bus`, placed before `hold`.** The order is now `age_s`,
  `delivered_for`, `for_bus`, `hold`, and the fields after `hold` follow. Code that builds a `BusMessage`
  positionally past `age_s` must pass those later fields by keyword, or each lands in the wrong field.

**Added.**
- `ComposeIOBus.subscribe_receipts(name, callback)`: `callback(message)` with the `BusMessage` of a STATE receipt on the
  exact name, also when the value equals the last; it runs after the retained-command drop. `unsubscribe_receipts(name,
  callback)` removes one. `subscribe_receipts` hears a STATE in these cases, each covered by a test:
  - a local `ComposeIOBus.publish_state` (`tests/test_subscribe_receipts.py::test_every_receipt_local_and_delivered_and_subscribe_stays_on_change`);
  - a transport delivery that carries no `delivered_for` mark, to a connector attached before the subscription (the same test, and
    `tests/test_delivered_for.py::test_a_copy_with_no_marks_goes_to_everyone_as_before`);
  - a transport delivery for the exact name from a transport that marks its copies, to a connector attached before the
    subscription (`tests/test_delivered_for.py::test_one_copy_per_subscription_reaches_each_subscriber_once`).

  It is known not to hear: `ComposeIOBus.forward()` (the bus bridge that calls it comes in a later version); the
  `composebus.peer` module's `CriticalAckOrigin.publish_critical` and its retries; a copy that a marking transport sends for
  a pattern when the connector was attached after the subscription; a STATE for a name whose change subscriber raises.

  Other paths are not specified in 0.1.7; a later release delivers receipts from one place.
- The delivery marks `BusMessage.delivered_for` (the subscriptions of the receiving bus a copy is for, a frozenset of
  exact names and patterns, or None for all) and `BusMessage.for_bus` (False on a copy that serves only those). A
  transport that receives one copy of a publish per matching subscription (composeio's MQTT transport routes each copy
  by its MQTT 5 subscription identifier) sets them, and the bus hands the copy's state to the pattern and receipt
  subscribers it names; the freshness receiver, events and the on_message monitors take the copy marked `for_bus`.
  Neither is serialised. A transport that sets neither delivers to everyone, as before.
- `composebus.transport.reset_delivery_marks(msg)`. The marks mean something only on the bus whose transport set
  them, so every re-send path resets them on its copy: `send_message` (and every publish through it), `forward` and
  `with_gateway`. A message one bus received and relays or forwards carries no delivery marks to the next bus.
- `ComposeIOBus.subscribe`, `subscribe_receipts` and `subscribe_pattern` return False: the bus hands the new
  subscriber no value at the join (above).

**Also in this release: the kernel half of the ComposeBus media lane** ([SPEC:BUS-MEDIA-LANE], spec 108).

- **`LinkDeclaration` has an 18th field, `media_bytes_per_s`** (None, unknown, by default; finite and
  not negative when set; 0 means the link carries no media bytes). It is checked like the other rate
  fields and listed by `unknown_fields()` when None. Code that counts the fields, or builds a
  declaration from all of them, sees one more.
- **`composebus.media`** (new, standard library only): the 28-byte little-endian frame header
  (`pack_frame`, `unpack_frame`, `MalformedFrame`); `MediaLaneTransport` with `publish_media`,
  `subscribe_media` and `counters` (the sequence per lane and variant, a one-frame newest-wins slot per
  subscription, the over-budget holder that sheds to `media_bytes_per_s` in a one-second window);
  `MediaSubscription` (counters `received`, `delivered`, `superseded`, `dropped_oversize`,
  `dropped_malformed`, `dropped_out_of_order`, `late`, `present_at_degraded`; `stalled` after
  `no_signal_after_ms`, default 2000; `last_age_ms`); `require_media_link` and `MediaRouteRefused` (a
  media route on a link whose `carried_kinds` does not hold `media`, unknown included, is refused at
  start); the in-process lane `InProcessMediaLane(media_bytes_per_s, clock, *, options=None)`, whose
  budget is required (leaving it out raises ValueError naming it; there is no `LINK_IN_PROCESS_MEDIA`
  constant). Optional settings are frozen dataclasses passed as `options=`: `InProcessMediaLaneOptions`
  (`hub`, `link`, `monotonic`, `beyond_home`) and `MediaSubscriptionOptions` (`no_signal_after_ms`,
  `clock_shared`, `bus_time`, `monotonic`, `on_close`; the lane's `subscribe_media` gives every one).
- **The gate refuses unknown and off-home links.** `require_media_link` refuses a link whose
  `media_bytes_per_s` is None (unknown is read as the weakest) and a lane the operator marks `beyond_home`
  (such a link carries state, event and log one way only). A budget of 0 is refused at start too: the link carries no media.
- **Newest wins down to the network.** A frame goes out only when the budget window allows it and the
  lane's network has sent the frame of that variant handed to it before (`_ready`); otherwise it waits,
  one per lane and variant, and a newer one replaces it, counted `shed`. A frame still waiting at
  `stop()` is counted `shed`, so `published + shed + send_failed` is every frame offered. A variant
  that waits on its network never holds up another.
  `MediaLaneTransport.counters()` also gives `connect_failures` (0 for a lane in memory), and
  `published_count(lane, variant)` the frames of one lane and variant handed to the network.
- **A frame too large for the link is refused at publish.** `publish_media` raises
  `MediaFrameTooLarge` (a ValueError) for a
  frame whose header and codec bytes exceed the link's `max_payload_bytes`; a lane's subclass may add a
  limit of its network's in `_check_payload` (the MQTT lane adds the broker's Maximum Packet Size).
- **`stop()` closes the lane first.** It marks the lane stopped under its lock before it closes
  anything; a `publish_media` or `subscribe_media` that had not taken the lock by then raises
  RuntimeError and reaches no network, and the lane's timer sends no held frame after it. A closed lane
  refuses before it looks at the arguments. `stop()` returns within 2 seconds although a subscription's
  callback blocks: every subscription is told to close first, their threads share one deadline, and one
  still running is left and counted `stuck_callbacks`.
- **A held frame can be withdrawn.** `discard_held(lane, variant)` drops the frame the lane holds for
  that lane and variant, if any, counts it `shed` and returns whether one was dropped. A `present_at`
  whose milliseconds do not fit 64 bits raises ValueError.
- **Time on the lane** follows the bus bridge's rule for time: a receiver acts
  on a frame's `present_at` and counts `late` only when the lane's link declares `clock_shared` True;
  otherwise it treats `present_at` as now and counts `present_at_degraded`. Late and age are judged with
  the lane's `clock` (an app passes its bus's `bus_time`), else with the same held wall clock
  (`HeldWallClock`).
- The media lane needs no change to `ComposeIOBus`. A bus that never opens a lane never imports the module.

## 0.1.6 (December 2026)

The kernel half of the general bus bridge ([SPEC:BUS-BRIDGE] r4, [SPEC:PEER-TRANSPORT] r3,
[SPEC:BUS-GATEWAY-IDENTITY] r3); this release is its kernel and its peer transport (below). The bridge and ComposeApp's use of it come in later releases; this release gives them the kernel they build on.

**What can break you.**
- **A transport_id is unique per bus.** Every transport has one: `Transport.transport_id`, read-only, defaulting to the
  class's `kind` (`transport` on the base, `inproc` on `LocalTransport`). Attaching a second transport with an id already
  attached to the bus, or any id containing `:`, raises `ValueError` and leaves the bus unchanged. Two transports of one
  kind on one bus take explicit ids: `MyTransport(transport_id="b")` through the new keyword-only base constructor
  argument, or set `kind` on the class.
- **A transport can't set `self.transport_id`.** It is a read-only property now, so a subclass of `Transport` that assigns
  it raises `AttributeError`. Pass the id on instead, `super().__init__(transport_id="b")`, or set `kind` on the class.
- **The kernel seq is one 32-bit counter per (bus, source, namespace)**, not one 16-bit counter per bus. `bus._sequence`
  is gone; `_next_seq(source, namespace)` is the one counter, and it is now locked. `_next_seq()` without arguments still
  works: it counts in a counter of its own (the pair of two empty names), so its numbers are not those of any
  (source, namespace). No number is ever 0, which a receiver reads as "no sequence": at the 32-bit wrap it goes from
  2^32-1 to 1. The counters are never evicted (an evicted pair would restart at 1 and hide loss); `seq_counter_pairs` is
  how many the bus holds.
- **A local publish never writes the caller's message.** `send_message` (and every publish through it) sets the
  local-publish marks (`arrived_via` "", `via_gateway` False, the loopback token, `publish_ordinal`, a command's first
  `ttl_ms`, the do-not-hold and do-not-retain marks) on a copy, and the copy is what the connectors, the log and the
  on_message callbacks get. A relay that hands a message it received, stamped, to another bus's `send_message` no longer
  unstamps it for the first bus's later callbacks.
- **A local connector dispatches arrivals.** The bus registers its incoming dispatch on local connectors as on external
  ones, so a message another bus hands to a `LocalTransport` this bus shares now reaches this bus's subscribers. The bus's
  own publish coming back through its own local loop is recognised by a private loopback token and is not delivered twice.
- **A connector attached to a started bus is wired by the kernel.** `attach_connector` (and the `_global`/`_remote`
  slot setters) on a bus that has started registers the incoming dispatch, arrival stamp included, at the attach, so a
  late connector's messages never reach a subscriber or a guard unstamped. The wiring is idempotent per transport: a
  caller that also calls `_wire_transport_incoming` (0.1.5's ComposeApp did) adds no second dispatch, and a second
  `start()` no longer wires twice. The caller still starts the connector.
- `BusMessage` refuses a malformed `gw`, `ttl_ms` or `present_at` with `ValueError`, at construction and in `from_json`.

**Added.**
- `BusMessage.gw` (the id of the bus bridge that last forwarded it, 1 to 8 characters from `[a-z0-9-]`; the bridge itself
  comes in a later version), `ttl_ms` (a command's remaining lifetime) and `present_at` (the bus time at which it should
  take effect; reserved, not scheduled). Each is written by `to_json` only when set. `check_gateway_id`, `with_gateway`, `is_relayed`, `gateway_id_for_app`,
  `namespace_hash`, `claim_namespace_hash`, `SeqChecker` and `pattern_matches` in `composebus.transport`.
- `BusMessage.arrived_via` and `via_gateway`, local arrival fields that are never serialised. The bus stamps
  `arrived_via` (`<transport_id>` or `<transport_id>:<detail>`) on a copy of every message that enters through a
  connector, and clears both on a local publish.
- The attachment registry: `attach_bridge(bridge_id, allows, routes=None)`, `detach_bridge`, `mark_protected`, and
  `attachments()`, an immutable snapshot with `bridges`, `bridge_routes`, `transports` and `protected`.
  `Transport.allows(name, peer_id=None)` (False on the base), `has_session`, `on_attach(bus)` (called once per
  registration) and `encoded_size(message)`. `attach_bridge` is for the bus bridge of a later version. It refuses, with
  `ValueError`, an id that no message can carry in `gw`.
- `ComposeIOBus.forward(msg, dst_ns)`, the republish of that later bridge: keeps source, seq, scope and gw, drops the
  legacy `data["relayed"]` mark and the arrival flags, assigns no seq and stamps no ttl_ms.
- `ComposeIOBus.publish_entry(msg, transport_id)`, for a frame a host puts on its bus on another party's behalf (a
  plug-in child's): it runs exactly the local publish of a STATE or EVENT (the publish whitelist, the engine, every
  connector including the global ones, the message log, the post-publish hooks), and every LOCAL delivery (local
  connectors, the message log, on_message callbacks) sees a copy with `arrived_via = transport_id` and `via_gateway`
  False, so a guard never reads it as native. Global and remote connectors get the plain publish. A `transport_id` not
  attached to the bus, or another message type, raises `ValueError` and publishes nothing.
- `declare_command(name, scope, expiry_s=None)` and `Namespace.expiry_s`: a local publish on a command with an expiry
  carries `ttl_ms = max(1, int(expiry_s * 1000 + 0.5))` unless its publisher set one. `Namespace.event_max_age_s`
  (default 60), set through `register_namespace` and `ensure_namespace`.
- `bus_time()`, the bus time in the `_bus/time` base: this host's wall clock (`time.time()`) at full resolution, kept
  monotone (it never returns less than its last value). A `_bus/time` tick does not move it: present_at crosses a link
  unchanged only under `clock_shared`, where the hosts share one clock. The private `_bus_time` is unchanged, and the
  time plugin (`TimeEngine`) is as in 0.1.5. `late_present_at` (per (source, namespace): count
  and last lateness, at most 1024 pairs) and `late_present_at_evicted`.
- `BusMessage.publish_ordinal`: one bus-wide order of local publishes, set at every local publish (forward included)
  from a monotonic counter that never wraps. Local like `loopback_token`: `to_json` never writes it, `from_json` never
  reads it, and the arrival stamp clears it. It orders two writers on one bus, which the per-(source, namespace) seq no
  longer does (composeio's `RetainedReassert` reads it).
- Each bus's own priority tier table: `register_namespace_priority`, `priority_for_namespace`, `priority_for`.
- `message_callback_count()`. The on_message walk now iterates a copy of the callback list, so a callback added or
  removed during a delivery changes the next delivery only.
- `composebus.transport_contract`: `LinkDeclaration` (17 fields, every one unknown by default), `TransportProfile.link`,
  `link_declaration`, `LINK_IN_PROCESS`, `TIME_RELATIONS`, `apply_link_time_relation`, and the CAN gateway rules
  `GATEWAY_NODE_ID_MIN`/`MAX`, `require_gateway_node_id`, `prefixes_allowed` and `check_state_size`.
- `LocalTransport(transport_id=None, actuation_allow=())`: the operator's actuation table (`actuation_allow`,
  `set_actuation_allow`, `allows`), and a warning at attach for a wildcard of it that covers a protected name.
  `ActuationAllowMixin` gives the same table to another transport: its constructor takes the keyword `actuation_allow`
  and hands every other keyword on to `Transport`, so a subclass can carry both base keywords through `**kwargs`.

### The peer transport and the tick helpers

The peer transport moves from composeio into this package as `composebus.peer` (`PeerHub`, `PeerLink`, the frame and
`MuxConn`, the outage buffers, `MirrorIndex` and `Resolution`, `CriticalAckOrigin` and `CriticalAcker`, `ActuationGuard`
and `Consent`), with the tick helpers in `composebus.tick`. Neither imports composeio. `composeio.peer` and its seven
moved submodules are now aliases of these modules (the same objects), and `composeio.source_bus` re-exports
`guarded_tick`, `park` and `start_tick_thread`.

**What can break you.**
- **A peer segment upgrades together.** `hello` and `hello_ok` carry the sender's composebus version (`version`); a
  0.1.6 hub refuses an edge that sends none or one older than 0.1.6, and a 0.1.6 edge refuses such a hub, with reason
  `peer-version-mismatch`. Each side counts it in `version_refused` and keeps the last in `last_version_refusal`.
- **A message crosses as it was published.** The frame carries the whole envelope (source, seq, gw, ttl_ms,
  present_at, every data key), and the far bus stamps `arrived_via`: `<link peer_id>` at an edge,
  `<hub peer_id>:<session peer_id>` at a hub. The transport no longer writes `data["relayed"]`, `data["peer"]` or the
  `peer:<id>/` source prefix, and no longer refuses to forward a relayed message. `CriticalAckOrigin` matches an ack on
  its unchanged source.
- **`ActuationGuard` decides by route.** Input that entered through a transport is accepted when that transport is
  attached and its operator table (`actuation_allow`, `allows(name, peer_id)`) allows the name; input with a `gw` when
  an attached bridge allows it (the bus bridge comes in a later version; with none attached, such input is refused); the
  legacy relayed mark is refused; a local publish is native. A transport table or bridge predicate that raises while the guard
  asks it is refused with reason `allows-error` (the guard fails closed). `opt_in` is removed (a
  call raises `AttributeError`). `refused` is now the last 256 records (namespace, source, arrived_via, gw, reason)
  rather than (namespace, source) tuples; `refused_counts` counts per reason; the first refusal of each (namespace,
  reason) is logged and published once as a `_bus/fault` event with reason `actuation-refused`. `protect` returns the
  consents that allow the name, as `Consent(kind, id, peer_id, pattern)`, and warns for each wildcard among them.
- **A command or a critical write is never held across an outage.** On a `PeerLink` (one hub), while the link is down
  `send` returns False, the sender's bus gets a `_bus/fault` event with reason `link-down` (and the cid of a critical
  write), and `refused_while_down` rises; `CriticalAckOrigin` resolves such a write as `link-down` at once. A `PeerHub`
  has several edges, so its rule is by route: a name is routed when the scope of at least one known edge (live, or down
  and not yet forgotten) covers it. For a name no known edge covers, the hub is not a route: `send` returns True and
  does nothing. For a routed name, the hub fails a command or critical write fast only when it is carried by none of the
  edges in scope: `send` returns False, one `link-down` fault is delivered (naming the edge when exactly one is in
  scope), and `refused_while_down` rises. When a live edge in scope carries it, an in-scope edge that is down gets no
  fault and no hold (a fault would report a write that did actuate, and a caller that retried on it would actuate
  twice); each such edge is counted in `dropped_while_down`. State written while down crosses once, its latest value, on
  reconnect. From the edge it reaches the hub's bus. From the hub it reaches only the link's mirror, which
  `PeerLink.resolve_state(name)` reads; the edge's own bus, and who subscribes on it, get only what changes after the
  reconnect. The same holds for what the hub's bus held before an edge joined. Events are held (at most
  `event_buffer_cap`, default 1024, the oldest dropped) and replayed after the state with `data["replayed"] = True`,
  unless older than the smaller of their namespace's `event_max_age_s` and the transport's.
- **Frame limits are by kind.** A data frame (state, write, critical, ack, event) is limited to the declared
  `max_payload_bytes` (65536 unless configured). A control frame that carries the join index or a fetch result
  (`hello_ok`, `subs_ok`, `fetch_res`) is limited on receive to the new `max_control_frame_bytes` option on `PeerLink`
  and `PeerHub` (16 MiB unless configured); every other frame is limited to `max_payload_bytes`. A sender refuses a data
  frame over `max_payload_bytes` before it is sent or held (`send` returns False), and so a held event that its replay
  mark takes over the limit; a received frame over its limit closes the session. Each case rises `oversize_refused`. A
  hub applies the data limit to a frame before the handshake too.
- **Hub refusals at the handshake.** A hello whose peer_id is not a valid id (empty, or containing `:`) is refused with
  reason `bad-peer-id`, as one whose peer_id is a live session's is refused with `peer-id-in-use`.
- **A transport's own fault is marked `<transport_id>:`.** The `link-down` fault a peer transport delivers about itself
  reaches the bus stamped `arrived_via = "<transport_id>:"`, with an EMPTY detail. `CriticalAckOrigin` accepts a
  `link-down` fault only with exactly that stamp, a `transport` in its data that matches, and that transport attached to
  its bus; a fault that crossed a link carries that link's own stamp and never counts. The rule for a transport author:
  if your transport writes an arrival detail (`<transport_id>:<detail>`), the detail must be NON-EMPTY, or the arrival
  reads as the transport's own fault.
- **CanBridge acks with its plain acker id.** The ack `CanBridge` delivers for a critical write now has the designated
  acker's module id as its source, where 0.1.5 wrote `peer:<node>/<acker>`. An origin sees that source, and a
  `CriticalAckOrigin` expecting the acker matches it unchanged. Code that matched the `peer:` form must match the plain
  id.
- **A hub session's peer_id is unique.** A hello whose peer_id is a live session's is refused (`peer-id-in-use`); a
  peer_id containing `:` raises `ValueError`. `PeerHub.is_connected` is True while a session is live.
- **Only the first five constructor parameters are positional.** `PeerLink(host, port, subscriptions, auth_token,
  peer_id)` and `PeerHub(auth_token, resolver, host, port, peer_id)`; every other option (`backoff_initial`,
  `backoff_max`, `jitter`, `connect_timeout`, `auto_reconnect` and those below) is a keyword. An unknown keyword raises
  `TypeError`, and a `transport_id` other than the peer_id raises `ValueError`.
- **`PeerLink` refuses one text as its `subscriptions`.** `PeerLink(host, port, "hub/*")` was read as the five patterns `h`,
  `u`, `b`, `/` and `*`, and the last one matches every name. It raises `TypeError` now, and a pattern that is no text, or
  an empty one, raises `ValueError`: write `["hub/*"]`. A hub refuses an edge whose scope is no list of texts, with reason
  `bad-subs`, where it read the scope as empty.
- **`PeerHub` refuses a port outside 0 to 65535 in its constructor**, with `ValueError`; before, only the start failed. It
  compares the token in constant time.
- **An edge gets no value of a name that the hub's bus would not send it.** The join index held every name in the edge's
  scope, also one declared `Scope.LOCAL`. The later changes of such a name are never sent, so the edge's mirror went on
  showing the old value. The index (at the first join, after a reconnect, and when `subscribe_pattern` widens the scope)
  now holds only the names that the bus would send the hub live: none of scope LOCAL, and one of scope REMOTE only for a
  hub attached as `remote`. A hub that is bound to a bus (`bind_bus`) but not attached to it gives out no name. An edge
  can write a name of scope LOCAL as before.
- **A blank host of `PeerHub` is this computer, not every address.** `PeerHub(host="")` listened on every address; a blank
  host, or None, now means `127.0.0.1`, as when no host is given, and a host that is neither a text nor None raises
  `TypeError`. A hub that is opened to a network (`host="0.0.0.0"`) writes one WARNING line with the address and the
  port, which says that it has no login when no `auth_token` is set.
- `guarded_tick` logs its failures through the `composebus.tick` logger, and a recovery at info rather than warning.
- `LinkDeclaration.max_payload_bytes` must be an int: a float raises `ValueError`.

**Added.**
- Keyword options on `PeerLink` (`up_patterns=None`, `clock_shared=None`, `actuation_allow=None`,
  `event_buffer_cap=1024`, `event_max_age_s=60`, `max_send_msgs_per_s=1000`, `max_receive_msgs_per_s=1000`) and the
  same on `PeerHub` but `up_patterns` (its `actuation_allow` maps a session peer_id to its patterns); events cross on the
  `evt` channel, hub to edge within the session's scope and edge to hub only for names matching `up_patterns` (none by
  default).
- `profile.link`, the peer link's declaration (65536-byte payloads, 1000 messages a second each way unless configured,
  ordered, lossy, retains state, carries identity, source, seq, gw and present_at, replays events, `max_hold_s` the
  event age limit, `clock_shared` as given); present_at is removed on arrival, and counted in `present_at_degraded`,
  unless `clock_shared` is True.
- Read-only counts on both: `malformed`, `present_at_degraded`, `version_refused`, `last_version_refusal`,
  `session_failures`, `events_dropped`, `events_age_refused`, `oversize_refused`; on `PeerLink` also `reconnect_count`,
  `refused_while_down` and `tick_failures`; on `PeerHub` `refused_while_down`, `dropped_while_down`, `session_count` and
  `has_session(peer_id)`. Both have a read-only `max_control_frame_bytes`.
- `PeerLink.subscribe_pattern` widens the scope of a live session on the hub before it returns.
- A peer connection that ends drops what still waited in it at once. It was never sent before either, but its memory was
  kept until Python's garbage collector came by.
- `composebus.tick`: `guarded_tick` (returns a `GuardedTick` with a read-only `failures` count), `park`,
  `start_tick_thread`, `health_ns`.

## 0.1.5 (2026-12-08)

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
