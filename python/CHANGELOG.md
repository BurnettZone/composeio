# Changelog

## Unreleased

- **The actuation guard takes input from the WebSocket, the MCP endpoint and a ComposeApp crossover as the host's own.**
  This is stated here and in the guard's documentation, and no code changes: a WebSocket client's frames (`WSPeer`), a
  call of the MCP endpoint of a ComposeServer, and what a `ComposeApp` crossover forwards from its other bus are put on
  the bus with a plain publish call, so `ActuationGuard` drives a protected name from them without an `actuation_allow`
  entry, as it did in 0.1.4 and 0.1.5. Only input that entered through an attached transport is judged by that
  transport's table, and a plug-in child's frames never drive a protected name on the bus they enter. What a crossover
  forwards counts as the host's own, also when it first came from a transport or a plug-in child. The 0.1.5 entry below
  says that a plug-in child's frames never drive a protected name; that was too wide, because it holds on the bus they
  enter and not for what a crossover forwards from there.
- **A plug-in config that is refused parks with `config:` reasons.** When a ComposeServer tenant manifest carries a
  config that an installed plug-in's schema refuses, the loader parks that plug-in with one `config:<field>` reason per
  invalid field, not with a `resolve:` reason. This needs a compose-plugins whose `configure` raises `ConfigRefused`,
  so composeio's next release pins a compose-plugins later than 0.6.1.
- `composeio` exports `ArgSpec` and `DictionaryError` (from `composeio.app_dictionary`) and `park` (from
  `composeio.source_bus`), each the same object as in its home module.
- The render engine declares a carousel widget's `goto_ns` a command and hands the widget every receipt of it
  (`ComposeIOBus.subscribe_receipts`, new in composebus 0.1.7, released 2026-12-27): the same index sent twice snaps twice, and
  a retained goto never moves a strip that starts late (it rests on `initial_index`).
- `app_launcher`: an `_app/<target>/open` payload may carry `{element: "<id>"}` (`[a-z][a-z0-9_]{0,31}`, else
  ignored); a `Target(..., flags=StartFlags(takes_element=True))` row is started with `--element <id>`. No row sets
  the flag yet. `Target`'s `transports=` argument moved into the same `StartFlags` (`flags=StartFlags(transports=True)`),
  so the constructor keeps its seven arguments; every row starts as before.
- A carousel's `goto_ns` must be an exact name: a glob (`carousel/*`, `a/+/b`, `x/#`) now stops the scene with
  `ValueError` (a goto is an instruction to one name; a glob there never matched anything).
- `composeio.kernel_calls`: the composebus calls composeio makes that an older composebus lacks, with the release that
  has each. A carousel on a composebus without `subscribe_receipts` (PyPI's 0.1.6) raises `KernelTooOld` naming
  composebus 0.1.7, not a bare `AttributeError`.
- composebus 0.1.7: `ComposeIOBus.unsubscribe_receipts`; a plug-in's `subscribe_receipts` is removed at its
  `stop`, as its other subscriptions are.
- MQTT transport: every broker filter is subscribed with its own MQTT 5 subscription identifier, and an arrived copy
  goes to the subscribers of exactly the filters it names, once. Where a bus's filters overlap (an exact name beside
  a pattern over it, or `*`) the broker sends one copy per matching filter, and each subscriber now gets a publish
  once; a retained value sent for a new subscription (a later pattern subscriber, or every filter after a reconnect)
  reaches that subscription's subscribers and nobody else's; equal bytes never suppress a publish. The bus's
  consumers of no one subscription (freshness, events, `on_message`) take the copy of the oldest live filter. A
  filter is subscribed once per connection. A broker whose CONNACK offers no identifiers gets subscriptions without
  them, one WARNING at connect, and every copy as it comes. No filter is ever unsubscribed, as before: when the last
  subscriber of a pattern leaves, the bus stops calling it, and the filter stays, so a pattern subscribed again is
  sent no retained copy and `_bus/*` never takes away the transport's own `_bus/#`. `copies_for_no_subscriber`
  counts copies for a filter that serves no subscription and is not the bus's own (`_bus/#` where `*` owns the
  topic). A pattern subscriber is called once per publish over overlapping filters (main called it twice, once per
  filter), with the value it last saw as `old`, the `old` of the first of main's two calls, so a change still reads
  as new != old.
- composebus 0.1.7: `BusMessage.delivered_for` and `BusMessage.for_bus`, set on an arrived copy by a transport
  that receives one copy per subscription (the bus hands the copy to those subscriptions' subscribers; unset, it goes
  to everyone, as before). They stay on the bus that received the copy: `send_message`, `forward` and
  `with_gateway` reset both on what they send, so a message relayed or forwarded to another bus reaches every
  subscriber there. A pattern subscriber's `old` is the value its subscription last saw for the name, also where
  another subscription's copy of the publish set the name first.
- A later consumer of a name or pattern the MQTT transport already subscribed (a second widget on one name, a
  plug-in reloaded, a receipts consumer after ComposeApp's late transport) gets what it gets on main: nothing at the
  join, then every delivery from its subscription on. The filter is not subscribed again for it, so the broker sends
  it no retained copy, and the bus hands it nothing (composebus 0.1.7's `subscribe`, `subscribe_receipts` and
  `subscribe_pattern` return False). A consumer that wants the current value reads `get_state`, as the render engine
  does for a hot-added widget. A callback given straight to `MQTTTransport.subscribe` for a name the transport
  already subscribes gets nothing at the join either (main sent a SUBSCRIBE for each call, so it got the retained
  value); it gets the next publish. No caller in this tree passes a real callback there.
- A connector attached to a bus after a pattern subscription is told that subscription (composebus 0.1.7): the MQTT
  transport routes every copy to the subscriptions it was sent for, so a pattern it was never asked for would hear
  nothing over it.
- `test_composebus_pin_has_kernel_calls` checks, with no variable set, the composebus this environment imports (a
  `python -I` child) against the version composeio pins, so a default run beside PyPI's 0.1.6 wheel fails. It also
  checks that composebus honours the delivery marks the MQTT transport sets (`composeio.kernel_calls.KERNEL_MARKS`):
  on 0.1.6 one publish over two overlapping patterns calls each pattern subscriber twice.
  `COMPOSEIO_PINNED_COMPOSEBUS` stays, as an override only.
- compose_plugins: a plug-in that calls `subscribe_receipts` on a composebus without it (PyPI's 0.1.6) gets
  `KernelTooOld` naming composebus 0.1.7 (`compose_plugins.kernel_calls`), not a bare `AttributeError`.
- composeio and compose-plugins pin `composebus==0.1.7` (was 0.1.6): both call `subscribe_receipts`, which the
  published 0.1.6 lacks, and composeio's MQTT transport needs its delivery marks. composebus 0.1.7 is released
  (2026-12-27, tag `composebus-v0.1.7`). composeio's own version is unchanged: the released 0.1.5 needs
  `composebus==0.1.6`.
- composeio and compose-plugins pin `composebus==0.1.8` (was 0.1.7), the in-tree kernel's version, which every in-tree
  dependent pins (`python/tests/test_composebus_pin_matches_tree.py`); compose-plugins' request and reply needs its
  `declare_command(..., keeps_value=False)`. composebus 0.1.8 is released with compose-plugins 0.7.0 (tags `composebus-v0.1.8` and `plugin-contract-v0.7`). On a name declared so, each send
  of a critical write, retries included, reaches an exact subscriber as a new value, so an exact subscriber that
  actuates acts once per send or retry: a name that drives an actuator should not be declared `keeps_value=False`.
  On the receiver, over the MQTT transport, "once per send or retry" holds on a broker that offers subscription
  identifiers (mosquitto does); on one that offers none every copy is for every subscription (the fallback above),
  so where the receiver's subscriptions overlap the name its exact subscriber is called once per matching
  subscription for each send or retry.
- A connector attached to a bus after an exact subscription is told the name (composebus 0.1.8), as it is told a
  pattern (0.1.7): over the MQTT transport an exact subscriber made before the attach was called by a pattern's copy
  at best, and on a `keeps_value=False` name by none, nor were its receipt subscribers. A transport that a started
  `ComposeApp` adds was already told every namespace by the app itself, and is now told the subscribed ones twice (the
  MQTT transport subscribes a filter once per connection); one added before the app starts, and one a bare kernel
  attaches late, are now told the names subscribed before them, which they were not.
- `ComposeApp` may declare an OPT-IN command dictionary: `command(name, args, kind, human=, agent=,
  agent_callable=True, namespace=, verb=)` with typed `ArgSpec` arguments (int, float, str, bool, enum; range,
  `max_len`, values, default), declared in `setup()` (a declaration or `remove_command` after `start()` raises
  `after-start`; the dictionary is fixed from start to stop), `remove_command`, the handlers `on_command` (a tell)
  and `answer` (an ask), `health()` and `publish_health()` (`<root>/health`, published at every `start()`), and
  `dictionary()`. One declaration derives the agent line, `<name>(<args>) — <phrase>` of at most 160 characters, and
  the retained entry `_dict/<app_id>` (revision, digest, a `gone` entry at stop). A tell is checked against its
  declaration before the handler runs, and a refusal is the event `<root>/cmd/_refused`; a retained copy is never
  acted on. A declared command with no handler refuses `start()`. An app that declares no command is unchanged, byte
  for byte. `.compose.yaml` carries the same declaration under `app.commands`, and `from_config` reads it. An ask is
  announced and reported `ask-without-host` until layer 1 is built (build step 2).
- `python -m composeio.app_conformance <module>:<AppClass>`: the dictionary's conformance check.
- `composeio.agent_door` and the script `composeio-agent-door --config door.yaml` (the `mcp` extra): one MCP server
  per agent over stdio with six tools, `list_buses`, `emit` (stamped `agent-<id>` by the door), `observe` (names,
  state, log, recent, inbox; bounded pages, where one message over the byte bound comes back alone, whole, with
  `page_bound_exceeded: true`), `subscribe` (a default-deny filter whose rules are the state `agent/<id>/rules`;
  `notice` rules publish `notice/agent-<id>/<kind>`), `list_apps` and `describe`. A second door with the same agent id
  is refused `contested`. The door's bus is a client: it beats but publishes no `_bus/time`. It writes into no
  session.
- Fixed, older than the door: a `ComposeApp` stopped and started again received none of its imports, state or
  events (the record of subscribed import names outlived `stop()`, so the next transport was never subscribed;
  since c916409). `stop()` clears it.

Needs the composebus of its tree (the release after 0.1.6, `media_bytes_per_s` and `composebus.media`) (spec 108: the ComposeBus media lane).

- `composeio.media` (new): `MediaDescriptor` and `MediaDescriptorError` (the stream description,
  schema `composeio.media/1`, parsed strictly: unknown keys, logins and secrets, bad types, ranges and
  patterns, more than 4096 bytes are refused naming the key), `DescriptionPublisher` and
  `publish_description` (retained STATE at start, every 5 s and at once on a change), `Envelope`,
  `VariantChoice` and `choose_variant` (the subscriber's choice of variant), `DemandPublisher`,
  `DemandTracker` and `parse_demand` (demand records refreshed every 5 s, live for 15 s from arrival;
  `DemandTracker.counters()` gives `skipped_no_demand` and `ignored_demand`), `DescriptionReader` (a
  subscriber's side: a refused description is logged, naming the key and the rule, once for each
  distinct field and rule since the last accepted description, so a fault whose value changes on each
  republish is one line; a line is at most 500 characters), and `MediaHealth` (every counter of the
  app's lanes, subscriptions, demand trackers, description readers and relays, and refused routes, on
  `<app>/health/media`, or `<app>/health/media/<name>` for one of several owners in an app).
  `DescriptionPublisher(bus, namespace, descriptor, *, options=None)` and `DemandPublisher(bus,
  stream_namespace, subscriber_id, variant, *, options=None)` take their optional settings (`interval_s`,
  `wall`, `monotonic`, `source`) as the frozen dataclasses `DescriptionPublisherOptions` and
  `DemandPublisherOptions`. A fitting
  variant that is not chosen is listed as `outranked`. Malformed network input raises only
  `MediaDescriptorError` (`parse_demand` answers None), which carries `field` and `rule`; a value it
  quotes is cut to 80 characters.
- A `MediaDescriptor` object is validated like JSON by `parse`, `publish_description` and
  `DescriptionPublisher`; a clock that gives a bad `updated_at` publishes nothing. The MQTT lane lets no
  reconnect in between its broker-limit check and the send. A `DemandPublisher` whose clock gives a
  negative or non-finite time raises ValueError and publishes nothing. The relay says `live` true only for
  a frame sent since its current source started; it withdraws the frame the lane holds for it when the
  source stops and at `MediaRelay.stop()`, which leaves the lane it was given running.
- `composeio.media_lane_mqtt.MQTTMediaLane` (new): a media lane over MQTT, one MQTT 5 connection of its
  own per lane name and role (client id `<control id>-media-<lane>-<pub|sub>-<six hex digits>`, unique per
  process, so two apps or two relays never evict each other), frames on `_media/<lane>/<variant>` at QoS 0,
  never retained, no replay after a reconnect; at most one frame per variant is in paho and not yet on
  the socket (a newer one waits in the lane and replaces the waiting one). A link drop forgets the
  frame waiting on the socket, and a disconnect between paho's `publish()` and the lane's record of it
  leaves no record (a connection generation), so no variant is left waiting after a reconnect.
  `stop()` closes the lane to new work first (a publish, subscribe or `open()` after that raises
  RuntimeError and opens no connection) and closes its connections together within about 1.5 s, also
  on a stalled link. A frame is refused at publish with ValueError, so it is never sent and never
  drops the connection, when it is over the lane's cap (`max_payload_bytes`, the frame header plus the
  codec bytes: 1,048,576 unless options set another) or makes a PUBLISH larger than the Maximum Packet
  Size the broker announced in its last CONNACK; the smaller limit wins (a held frame over a new
  connection's limit is not sent either, counted `send_failed` and `over_broker_limit`, and the lane's
  counters show `max_packet_size`). It is built as `MQTTMediaLane(broker, port, *, media_bytes_per_s,
  options=None)`:
  `media_bytes_per_s` is required with no default (leaving it out raises ValueError naming it), and every
  other setting is a field of the frozen dataclass `MQTTMediaLaneOptions` (`client_id`, `username`,
  `password`, which its repr leaves out, `max_payload_bytes`, `lane_brokers`, `reconnect_min_delay_s`,
  `reconnect_max_delay_s`, `clock`, which judges late and age, `monotonic`, and `beyond_home`, which
  refuses the lane at start). `MQTTMediaLane.for_transport(t, *, media_bytes_per_s, options=None)` takes a
  control transport's broker, port, login and client id (options that set the login or the client id
  at all, even to the default value, are a TypeError: those three fields default to None, meaning not
  given, and the lane resolves its default client id, `composeio`, itself). `MQTTTransport` is not changed.
- A demand record's name is declared with refresh interval 5 s and the interval is handed to the
  bus's transports when it is declared, so MQTT's message expiry (15 s) drops a record nobody refreshes
  at the broker; a clean stop only stops refreshing.
- `compose_projects/media_relay/relay.py` (new): an MJPEG-over-HTTP feed republished, byte for byte, as a
  bus-lane variant, only while a subscriber demands it; its description says `live` false until one of
  its frames has been handed to the network (a failed or held send does not count; its counters give
  `frames` offered and `published` sent) and false again when the source stops; it tries its source whenever a live
  demand exists (demand does not wait for `live`) and says `live` true again after the next frame sent; a
  frame the lane refuses for its size (`MediaFrameTooLarge`) is skipped and counted `over_lane_cap`,
  and the source and `live` are kept; it
  publishes its media health from `start()` to `stop()` under
  a name of its own, `<app>/health/media/<lane>/<variant>`, so two relays in one app, or two CLI relays,
  never replace each other's record; a relay refused at start writes its refusal to that name plus
  `/refused`, which no running relay writes. It is built as `MediaRelay(bus, lane_transport, target,
  source, *, options=None)`: `target` is a frozen `MediaRelayTarget(stream_namespace, lane, variant_id)`,
  `source` the http-mjpeg `MediaVariant` it reads (its URL, width, height, max_fps and max_frame_bytes),
  both required, and `options` a frozen `MediaRelayOptions` (`app_name`, `source_timeout_s`, `retry_s`,
  `poll_s`); `MediaRelay.from_description(bus, lane_transport, description, target, *, options=None)`
  takes the description's first http-mjpeg variant as the source.

## 0.1.5 (2026-12-24): composebus 0.1.6, gateway identity

composeio 0.1.5 needs `composebus==0.1.6` (0.1.4 needs 0.1.5), and its `plugins` extra (also in `all`) needs
`compose-plugins==0.6.1` (0.1.4 needs 0.6.0), which needs the same composebus. It carries the change of 0.1.4 below,
"listen on this machine by default", unchanged: 0.1.4 was a patch release on 0.1.3, and 0.1.5 is the next release
from the main line, which has that change too. The kernel's own changes are in `python/composebus/CHANGELOG.md`.

### Upgrading

- **A peer segment upgrades together.** `PeerHub` and `PeerLink` now send their composebus version in the handshake and
  refuse a peer older than composebus 0.1.6, or one that sends none (reason `peer-version-mismatch`). A hub or an edge on
  composeio 0.1.4 or older cannot talk to one on 0.1.5: upgrade every machine of a segment.
- **The peer transport now lives in composebus.** `composeio.peer.hub`, `link`, `frame`, `buffer`, `mirror`, `critical`
  and `provenance` are now the modules of `composebus.peer` under their old names (the same objects, not copies), so
  existing imports keep working. `composeio.peer` also exports `Consent`, `is_relayed`, `with_gateway`,
  `namespace_hash` and `claim_namespace_hash`. `composeio.source_bus` still offers `guarded_tick`, `park` and
  `start_tick_thread`, now from `composebus.tick`. The CAN adapters (`canbridge`, `canmap`, `frag`, `socketcan`,
  `mockcan`, `candecode`) stay in `composeio.peer`.
- **What crosses a peer link changed.** A frame carries the whole message, and the far bus records which link it came
  through (`arrived_via`); a peer link no longer writes the old `relayed` and `peer` marks or the `peer:<id>/` source
  prefix. `CanBridge` still writes both marks and the prefix on a state it receives from CAN, and both marks on its
  acknowledgement. Events now cross a link: from the hub to an edge within the session's scope, and from an edge to the
  hub only for names in `up_patterns` (none by default). While a link is down, a command or a critical write is refused
  at once instead of being held. `ActuationGuard` no longer has `opt_in`. The details are in the composebus changelog,
  "The peer transport and the tick helpers".
- **An actuation guard refuses transport input unless you allow it.** In 0.1.4 `ActuationGuard` drove a protected name
  from any state not marked as relayed, such as one from MQTT. Now a state that the bus received from an attached
  transport drives it only when that transport's `actuation_allow` covers the name (on a `PeerHub`, the entry for the
  sending session); this replaces `opt_in` on a peer link too. A plug-in child's frames never do. Input that a
  component puts on the bus with a plain publish call is still taken as the host's own and drives it, as in 0.1.4: for
  example a WebSocket client's frames (`WSPeer`), an MCP tool call, and what a `ComposeApp` crossover forwards from
  its other bus.
- **A CAN acknowledgement has the acker's own name as its source.** The ack `CanBridge` delivers for a critical write
  now has the designated acker's module id as its source (for example `can-ecu`), where 0.1.4 wrote
  `peer:<node>/<acker>`. `CriticalAckOrigin` matches it unchanged. Code that matched the `peer:` form must match the
  plain id.

### Changed

- Each built-in transport has a `kind`, and so a default `transport_id` that is unique per bus: `mqtt`
  (MQTTTransport), `can` (CANTransport), `uart` (UARTTransport), `canbridge` (CanBridge), and `ws` on WSPeer. Two
  transports of one kind on one bus take `transport_id=...`; a duplicate raises `ValueError` at attach.
- MQTTTransport, CANTransport, UARTTransport and CanBridge take the operator's `actuation_allow` table
  (`actuation_allow`, `set_actuation_allow`, `allows`) and warn at attach for a wildcard of it that covers a protected
  name.
- Each declares its link (`profile.link`): MQTT `rate_limited` False with an optional configured
  `max_send_msgs_per_s` and `max_payload_bytes` (capped at the protocol's 268435455); UART a send rate from its baud;
  CAN LINK-CAN-CLASSIC with a send rate from a bitrate passed explicitly (none from the backend default). The registry
  passes a CAN bitrate only when one is configured.
- MQTTTransport drops and counts in `malformed` an envelope whose gw, ttl_ms or present_at the kernel refuses, and
  removes `present_at` on arrival (counted in `present_at_degraded`), since its link does not declare `clock_shared`.
- CANTransport: `gateway=False`; a non-gateway refuses to send a relayed message (`relayed_send_refused`); a gateway
  listens 250 ms at start and refuses to start if it hears its own node id (`own_src_seen` after start); a namespace
  hash collision on send, subscribe or announcement is refused and counted (`hash_collisions`), never overwritten; a
  payload over 8 bytes is refused (`oversize_refused`); each frame's priority tier is its bus's
  (`bus.priority_for`); a received frame's src is its arrived_via detail and a frame from node id 12 to 15 sets
  `via_gateway`. `is_can_backend`, `controller_state`, `tec`, `rec` and `restart_count` (None: no backend reads them
  yet). `CanCounterCheck` is the receiver's 4-bit counter check.
- `composeio.peer.is_relayed` and `composeio.peer.provenance.is_relayed` are composebus's one predicate (gw, via_gateway
  or the legacy mark). `composeio.config.namespace_hash` is composebus's.
- The kinds are those of real transports only: `plugin` (the plug-in host's child bridge) and `channel`
  (channel_bridge) are not Transport classes and have no kind; `ws` is a class attribute of WSPeer, which is attached
  as a connector.
- CAN puts no per-name counter on the wire. The frame is shared with the C++ firmware (BP-CAN wire format v2), so the
  counter of REQ-CAN-EVENT-COUNTER waits for a wire format v3 decided with the firmware; `CanCounterCheck`, the
  receiver's check, ships alone. Until then a CAN receive-buffer overrun is not detected per name.
- `RetainedReassert` decides "newer" inside its own-publish window by composebus 0.1.6's bus-wide `publish_ordinal`
  (the per-(source, namespace) seq no longer orders two writers), and by seq on a composebus that sets no ordinal. The
  envelope test outside the window stays `(source, seq, ts)`.
- `ComposeApp` no longer wires a transport it adds after start: the kernel wires it at the attach.
- A config with two connectors of one kind stands up again: `transport_registry.assign_transport_ids` gives each
  connector of one config its own `transport_id` (an explicit `transport_id:` key, else the kind for the first of a
  kind and `<kind>-2`, `<kind>-3` ... in config order), and `composeserver.standup` uses it. Every registry type
  takes `transport_id`. SyntheticTransport (`synthetic`), ReplayTransport (`replay`), HttpRelayTransport
  (`http-relay`), MCPConnector (`mcp`) and WSConnector (`ws`) have kinds of their own instead of the base `transport`.
- CANTransport refuses an oversize message before it claims the name's hash, so a message it never sends no longer
  holds a hash a later colliding name could have used.
- Every HTTP server the package starts (the bus_storage and fingerprint_template_store plug-in faces, the web module,
  the DOM demo servers) now binds and listens without a name lookup (`composeio.http_nolookup`). The stdlib server asks
  a resolver for the host's name between `bind()` and `listen()`; on a slow resolver the port was bound but not
  listening and a client's connect timed out. The bus_storage plug-in logs the port the server bound (this differs
  from the configured port only when the configured port is 0).

## 0.1.4 (2026-12-24): listen on this machine by default

composeio 0.1.4 is a patch release on 0.1.3 that carries this change and nothing else. It needs composebus 0.1.5, as 0.1.3
does. `PeerHub`, which is in composeio up to 0.1.4 and in composebus from 0.1.6, gets the same change in both: see "A blank
host of `PeerHub`" in `python/composebus/CHANGELOG.md`.

### Security

- The parts of composeio that open a network port now listen on this computer only (`127.0.0.1`) until you name another address,
  and write one WARNING line (name, address, port, "no login") when they are opened to a network. Versions 0.1.0 to 0.1.3
  listened on every address (`0.0.0.0`) by default, without a login, in these places: the `composeio.plugins.bus_storage` plug-in
  (`http_host`, used when `serve_http` is true; off by default), the `composeio.plugins.fingerprint_template_store` plug-in
  (`http_host`, with its HTTP face on by default) and `composeio.web.WebBusModule` (`host`). The services in the source repository
  did the same: `bus_storage`, `fingerprint_template_store`, `coordination_relay`, `service_hub`, `print_services` and
  `composer_mcp` (called `intelligence_mcp` in 0.1.0). The ComposeServer WebSocket endpoint and the MCP endpoint already
  defaulted to `127.0.0.1`.
- **What you see if another machine used one of them:** its connections are refused ("connection refused") after the upgrade.
  This includes display boards that fetch their scenes from `bus_storage`. Set the host yourself: `"http_host": "0.0.0.0"` in
  the plug-in's config, `WebBusModule(host="0.0.0.0")`, or for a service its environment variable (`COMPOSEIO_HOST`,
  `FINGERPRINT_TEMPLATE_STORE_HOST`, `RELAY_HOST`, `COMPOSEIO_HUB_HOST`, `PRINT_SERVICES_HOST`, `MCP_HOST`). Use the address
  of one network interface instead of `0.0.0.0` where you can. Opening a service doesn't give it a login: do it only on a
  network you trust.
- **Containers:** a plug-in or a `WebBusModule` (port 8889 unless you set another) whose port you publish now listens on
  `127.0.0.1` inside the container, so the published port reaches nothing. Set `"http_host": "0.0.0.0"` in the plug-in's
  `config`, or `WebBusModule(host="0.0.0.0")`, and publish to this computer only where you can (`-p 127.0.0.1:PORT:PORT`).
- A blank host, or `None`, means "not set", so it is `127.0.0.1`. `attach_ws_endpoint(host="")` and `WSConnector(host="")`
  listened on every address before. Only the MCP endpoint still refuses a blank host.
- A host is a text. A list of hosts, which `WSConnector` used to pass on, raises `TypeError`: attach one endpoint for each address.
- The MCP endpoint refuses every way to write "every address" (`0`, `::0` and `0:0:0:0:0:0:0:0` too), not only `0.0.0.0` and `::`.
- A part that fails to start closes the port it had opened, and a WebSocket endpoint that failed to start can be started again.
- `composeio.listen_policy` makes the decision in one place (`listen_host`, `is_loopback`, `warn_if_open`). The services that are
  deployed without the package carry a copy, and a test compares the copies. Another test keeps a list of the files that could
  open a port, and fails on a new one until somebody has looked at it.
- `services/composer_mcp`: the image sets `MCP_HOST=0.0.0.0`, because a program on `127.0.0.1` inside a container can't be reached
  through a published port; publish with `-e MCP_PORT=8433 -p 127.0.0.1:8433:8433` to stay on this computer. The compose file
  uses the host's network and sets `MCP_HOST` itself: `127.0.0.1` unless you set another.

## 0.1.3 (2026-12-08)

### Changed

- composeio now requires `composebus==0.1.5` (was 0.1.3), and the `plugins` extra `compose-plugins==0.6.0` (was 0.5.2),
  which requires the same composebus. composebus 0.1.5 lets a namespace be declared a command (never retained, a retained
  copy never acted on); see `python/composebus/CHANGELOG.md`.
- A command no longer runs again at a restart. The print service's submit namespaces, the fingerprint casting commands, the
  open-window and curation intents (the launchers, the opener, the curator, the console supervisor's lifecycle, the
  widgets that publish them), the NFC driver's command namespace, the storage write request, the fingerprint enroll
  commands and the device restart message are declared commands. `restart_message` sets `retain=False` on its message.
  A copy the broker still holds from before is dropped by the receiver and counted. A command that must survive an absent
  receiver is not built here.
- The channel relay's composed-message namespace (`intelligence/<id>/compose`) is a command: a relay restart no longer sends
  the human's last message to the Intelligence again.
- The CAN bridge and the peer hub's hello index no longer hand a late joiner the last command. The WebSocket replay marks
  a command `retained`, and a bus that declared it drops the copy.
- `MQTTTransport` now subscribes with the MQTT 5 `noLocal` option on every `composeio/` subscription (`no_local=True`, the
  default; was `False`): the broker no longer hands a client its own publishes back. This fixes a bus that exports and
  imports one namespace ending a burst on an old value (1100 sends, final state 587). Pass `no_local=False` to get the
  loopback back. Foreign channels are not changed. A broker that only speaks MQTT 3.1.1 still refuses this transport's
  connection, as before; if paho cannot express `noLocal` the transport logs that once and the bus's own memory of what it
  sent (see the composebus changelog) suppresses the echoes. A publisher that no longer waits on its own echoes can send
  faster than before: a subscriber that reads slower than the burst can lose messages to the broker's own queue limit
  (mosquitto `max_queued_messages`, 1000 by default).
- A ComposeApp crossover now forwards EVERY state receipt across the membrane, a repeat as well as a change, in the three
  directions (export, import, route). It subscribed to the change callback only, so a steady signal crossed once and then
  went silent, and the far receiver read a healthy emitter as stale (one healthy emitter, the same state 20 times at 5 s:
  crossed 1 time of 20, judged STALE at 95 s; now 20 of 20 and fresh). The loop guard is unchanged (source "crossover"); a
  burst, a ring and a restarted publisher are bounded with exact counts. KNOWN limits, stated in the spec: the forwarded
  source hides the real publisher, and an app does not re-export, through another export or route, anything it received
  through an import, whatever the external names are (a relay is cut; the open item is a kernel `via` field, not built).
  An import now tells every transport to subscribe the name whether `connect()` comes before or after `start()`.
- A periodic source no longer ends on one exception. A tick that raised once ended its thread, the process stayed up and the
  last good value was served with no sign (storage monitor, time service, the print server heartbeat, the deliverable
  watcher, the fleet roster, `park` itself, the Composer MCP session heartbeat). `source_bus.guarded_tick` and
  `start_tick_thread` run a tick so that one failure is logged (the first with its traceback, then at 2, 4, 8 ...) and the next
  tick runs, and `park(on_tick=, name=, bus=)` says `failing`, `ok` or `stopped` as STATE on `_source/<name>/health`.
  A source that dies is seen as stale from its declared cadence; no "dead" state is published. A period lengthened by a slow
  tick is accepted. Two scans in the tests find the next unguarded `park` or thread loop. KNOWN and not closed: a receiver
  learns a source's cadence only if it declares it itself. The same now holds for the loops that were found beside them: the
  shared bus clock thread (a failure of its own loop is logged and the clock goes on; `BusClock.loop_failures` and
  `last_loop_error` say so), a plug-in child's health poll, the service hub's supervision loop, the carousel kiosk's
  self-heal poll, the NFC poller's loop and the peer link's reconnect loop (one failed session is logged and the link
  tries again after its backoff).
- `subscribe` and `subscribe_events` (the bus, a module, the plug-in bus proxy) now raise `ValueError` for a name with a `*`, a
  `#` or a `+` in it, where they used to accept it, make a namespace of that name and never deliver (`subscribe("a/+", cb)`
  never called back). For a family use `subscribe_pattern("a/*", cb)`. This is the one refusal of composebus 0.1.5.
- A scene or composer file that names a namespace with a `*` anywhere but a trailing `/*` (or the whole name `*`) is refused
  when it is loaded, naming the file, and no longer fails later while the widgets are wired.
- The publication check now refuses any commit whose author or committer address is not a GitHub noreply address (GitHub's own
  merge committer on a merge is the one exception), whether or not the address is on a private list.

### Fixed

- A fresh `pip install "composeio[mcp]"` (or `[all]`) got version 2 of the `mcp` SDK, and the MCP connector could not
  start: it uses the version 1 server interface, which version 2 removed. Both extras now require `mcp>=1.0.0,<2`.

## 0.1.2 (2026-12-01)

### Fixed

- The package README named compose-plugins 0.5.1 for the `plugins` extra. The extra has required
  `compose-plugins==0.5.2` since 0.1.1; the README now says so. No code change.

## 0.1.1 (2026-11-30)

### Fixed

- A heartbeat or `_bus/time` tick made while the MQTT link was down was held in the pending queue and sent on
  reconnect, where receivers took it as new; a node removed during the drop read alive for up to 3 more intervals.
  `MQTTTransport` and the peer link now drop a message marked do-not-hold (`BusMessage.hold = False`, declared by
  composebus 0.1.3 on those two namespaces) while disconnected and count it (`health()["pending_dropped"]`,
  `ReplayBuffer.dropped`); other messages are still held and flushed in order. A namespace can declare the same in YAML
  with `freshness: {hold: false}` (or `hold: false` in a scene's namespace entry).

### Dependencies

- composeio now requires `composebus==0.1.3` (was 0.1.2). A minor, additive kernel change: `ComposeIOBus` gains
  `default_plugins=` (choose the default plug-ins, for example a client bus without the `_bus/time` publisher) and
  proxy heartbeats (`beat_for` / `stop_beat_for`). Existing code is unaffected.

### Changed (breaking for MCP client configs)

- The MCP server that lets an agent drive the Composer app (the ComposeUX
  visual design application) is renamed so its name says what it drives:
  - directory and package: `services/intelligence_mcp`, `intelligence_mcp` ->
    `services/composer_mcp`, `composer_mcp` (run with `python -m composer_mcp`);
  - MCP server name: `composeio-intelligence` -> `composeux-composer`;
  - tool names: `composeio_*` -> `composer_*` (for example
    `composeio_get_state` -> `composer_get_state`, `composeio_add_widget` ->
    `composer_add_widget`); the old names are refused as unknown tools;
  - Docker service, image and container: `composeio-mcp` /
    `composeio-intelligence-mcp` -> `composer-mcp`.

  Any MCP client config, prompt or script that names the old server or tools
  must be updated.
- The server now serves ONE named bus. `BUS_ID` (or `--bus-id`, default
  `composeio-dev`) names it. The MQTT client id, previously the fixed
  `composeio-intelligence-mcp`, is now `composer-mcp-<BUS_ID>-<host>-<pid>`, so
  two instances never share a client id. The bus id appears in the server's
  instructions, in every tool description and in `/health`. The bus namespaces
  (`composer/intelligence/*`, `composer/command/execute`) are unchanged.

## 0.1.0

The first real release of `composeio` on PyPI. The name was previously held by
a 0.0.0 placeholder with no code.

### Included

- The bus, through the `composebus` kernel: `composeio.bus` and the other
  kernel module names resolve to the same module objects in `composebus`.
- The transports (MQTT, UART, CAN, WebSocket, HTTP relay, MCP, replay,
  synthetic) and `composeio.paho_compat`, which runs the MQTT transport on
  paho-mqtt 1.6.1 and on 2.x.
- `composeio.source_bus`, `ComposeApp` and the apps layer, and the `bus://` and
  `doc://` storage clients.
- The ComposeServer plug-in host (`composeio.composeserver_plugins`).
- The render engine (`composeio.render`) and Composer, with their runtime data:
  the font atlas, the parts catalog (YAML and SVG), the DOM runtime scripts,
  widget assets, the vendored `mermaid.min.js` with its MIT notice, the example
  surfaces, and the DSL conformance corpus with its runner.
- The `composeio` command-line tool.

### Not included

- The agent-operations packages: `decision_ops`, `defect_ops`, `magma_agg`,
  `self_sensor`, `session_sweep`, `deliverable_sweep`, `git_sensor` and
  `decision_extractor`. They depend on tooling that is not published and stay
  in the source repository. The few shipped modules that can use them import
  them only on use and fail with a clear message.
- `composeio.maker.projects` and the demo programs (`render/demo.py`, the DOM
  demo servers and pages, `mermaid_widget_demo.html`).
- The render conformance goldens (`render/conformance_golden`): the backend
  checker that reads them also needs a comparison script kept in the source
  repository, so `composeio.render.conformance.verify_backend` runs from a
  source checkout only, and says so when it cannot.
- The tests (they stay in the source repository).

### Dependencies

- Core: `composebus==0.1.2`, `pyyaml>=6.0`, `pydantic>=2.0`.
- Extras: `mqtt` (paho-mqtt >=1.6.1,<3), `render` (numpy, skia-python,
  freetype-py, PySDL2), `plugins` (compose-plugins 0.5.1), `uart` (pyserial),
  `terminal` (pyte), plus `ws`, `mcp`, `audio`, `nfc` and `media`. `all` is
  every runtime extra; it no longer includes pytest, which is in `dev`.

### Changed

- Importing `composeio.render` no longer imports numpy and skia-python; its
  exported names load on first use.
- `composeio.composeserver_plugins` imports without compose-plugins; building
  the plug-in host without it raises an ImportError naming the `plugins` extra.
- `composeio.plugins.fingerprint_manager` imports its `fingerprint_service`
  dependency only when the plugin is used, with an error saying where that
  package lives.
- The account card widget no longer has a built-in account name: with no
  `account_id` its title reads "ACCOUNT".
- `composeio.instance_home.agent_descriptor_dirs()` reads the FactLattice
  agent pool only from the `FACTLATTICE_AGENTS_DIR` environment variable.
  There is no longer a fallback to a folder in the home directory; a host that
  has an agent pool sets the variable (the per-host overlay can).
