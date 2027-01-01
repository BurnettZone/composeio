# Changelog

## Unreleased

- Needs `composebus==0.1.8`, with `declare_command(..., keeps_value=False)` (in this tree; see composebus's 0.1.8 section, not yet released).
- **Contract 0.7: request and reply on the bus, layer 1, the in-host core** ([SPEC:REQREP-REQUEST-REPLY]). A question that
  only one owner can answer is a request: an ordinary bus message on its verb's own namespace, `verbs/<verb>/request`,
  that ends in ONE of ten outcomes on the asker's reply namespace `replies/<kind>/<id>`: the owner's answer, or a
  refusal (`not-delivered`, `busy`, `down`, `unknown-verb`, `not-allowed`, `unstamped`, `bad-request`), `timeout(taken)`
  or `failed(taken)` that the host writes, each with one fixed text. Both names are commands declared
  `keeps_value=False` (composebus 0.1.8): afterwards each holds no value (`get_state` reads None;
  `test_reqrep_children.py::test_request_and_reply_are_never_retained`,
  `test_reqrep_core.py::test_request_namespace_keeps_no_value`), and a subscriber that comes later is given none of them
  (composebus's `test_a_subscriber_that_comes_later_is_given_none_of_them`). The known exception: the host bus's
  `message_log` (its last 1,000 messages, a public property) still holds the values published there, each request with
  its payload, `stamped_by` and `reply_to`. The host, never the asker, writes `stamped_by`, `bus_id` and `reply_to`; a
  request that carries any of them is `unstamped`, a stop. Only the operator's consent lets a plug-in ask, answer or
  watch a verb: the manifest key `verbs` (`answers`, `asks`, `watches`, at most 16 each) has its own consent lines and
  grants `verb.answer:`, `verb.ask:`, `verb.watch:`, and each verb has one owner on a host. A verb name is one word, or
  two joined by one dot (`<category>.<action>`, for example `notify.send`), each word `[a-z][a-z0-9_-]{0,31}`; it is
  used whole in `verbs/<verb>/request` and in the grants, and `compose_plugins.requests.VERB` is the one pattern that
  the host, both libraries, the manifest and the consent check. `HOST_CONTRACT` is 0.7 with its own schema file; a
  manifest of an earlier contract is read as before, and one with `verbs` is refused naming the key and 0.7.
- **For plug-in authors**: `compose_plugins.requests` has `Asker` (blocks for one `Outcome`; `Outcome.stops` is True for
  `not-allowed` and `unstamped` only), `Owner` (one request at a time; what `handle` returns is the answer, a raise is
  the error) and `Request`. A plug-in with `verbs` gets `request_link` before its `start`. Layer 1 keeps no record by
  which to know a repeat: a repeat after `timeout(taken)` carries a NEW `request_id` and the SAME `idem_key`, and the
  verb's owner makes it harmless. An in-process plug-in that makes an `Owner` calls its `close()` in its own `stop()`:
  the host does not, and until then the owner's worker thread waits for the next request.
- **For hosts**: `RequestHost` is the host role with no child plug-in (a standalone door is one), and `PluginManager` is
  built on it: `host_verbs`, `register_owner`, `request` (a future that every outcome resolves, on the ONE
  `dispatch_thread`), `set_may_ask` (layer 2's hook, then layer 3's; both must allow), `carry`, `counts`, and the
  keywords `request_queue_limit` (256) and `request_queue_bytes` (4 MiB) for each owner. A request line to an owner is a
  COMMAND of the link's writer, never dropped or replaced; a consented watcher gets it as an EVENT. A line of a child
  under `verbs/` or `replies/` is bounded by 256 KiB as JSON, not by the 64 KiB weight of other lines (a control frame
  is weighed as before, whatever `ns` it names). An ending owed to a child counts in its link's `queue_bytes`, never
  in `queue_limit`; a child that reads too little to take its endings within `queue_bytes` is ended as stuck, as by
  the write timeout (one ending larger than `queue_bytes` is still delivered when no other is owed). Requests and
  answers are judged by their arrival, stamped before any wait for the dispatch thread: an answer that arrives after
  the deadline is unmatched and the request ends `timeout(taken)`, and a request that arrives before its deadline is
  never `bad-request` for it; a hand-off made on the dispatch thread (a done-callback, an in-process listener) is
  judged by the clock at its call. A request after `close()`, or one the dispatch thread still decides once `close()`
  has begun, resolves at once as `not-delivered` and never becomes pending. `close()` called on the dispatch thread
  never waits: that thread ends what is queued as `not-delivered` and stops; each pending request gets exactly one
  ending, also when `close()` races the dispatch thread; `close()` may be called again as often as wanted. A
  `may_ask` hook that asks again with the request's own `request_id` gets that request pending, and the request it
  was asked for is `bad-request`, as a duplicate. A plug-in's status is recorded at the moment it changes, under the
  run's lock, and `status()`, `resume()` and the request decisions read that record; a recorded `failed` or `stopped`
  ends the owner's pending requests at once. Telling the host is separate: each plug-in name has one thread of the
  manager's own (`StatusTeller`) that calls `publish_status` with the recorded statuses, in order, never two at once;
  no caller does (not a child's reader, `tick()`, `enable`, `resume` or `disable`), so the host may hear a status
  after the call that caused it returned. The record is the authority and the tell a notice of it: the host hears
  every change of state, newest last, but repeats of one state may be coalesced (`degraded(a)` then `degraded(b)`,
  neither told yet, is told as `degraded(b)`), and under a `publish_status` slower than the statuses at most 256 wait
  for each plug-in: beyond that the oldest are dropped. Both are counted for each plug-in name in
  `PluginManager.statuses_coalesced` and `statuses_dropped`, and a drop is logged (the first, then at most a line in
  10 s, with the total, written with no lock held). A status that a start waits for is never coalesced or dropped
  while it waits; a start stops waiting at its bound, and one made from inside `publish_status` does not wait. The
  status just recorded is never the one dropped. The thread starts with the first status and ends when the plug-in
  is stopped and nothing is queued; `close()` lets it tell what is queued for at most 5 s and logs what is left. A
  manager dropped without `close()` is collected, which ends its tellers, only while it has started no dispatch
  thread: once it has decided a request or been given an owner, that thread keeps it, and only `close()` ends both. A
  `publish_status` that raises is logged once for each kind of error, counted, and the next status is told. A start
  (`enable`, `resume`, `upgrade`) waits, after the operation's lock and for at most its start bound (15 s), for the
  host to take its own run's first status, and only it gets that status's error: a start whose `running` the host
  could not take, or did not take within the bound, is a failed start, its run stopped, as in 0.5.3. A failed child's
  stop is told `stopped`. `health_reason()` is asked with no lock held, so `PluginManager.close()` on the
  dispatch thread cannot deadlock on it; each result carries its probe's number, and one older than the newest taken
  is dropped. Each run carries a generation, one more at each start and at the run's `stopped`: a report of a run
  that was replaced (a resume) or stopped (a disable) is dropped and counted in `PluginManager.statuses_superseded`,
  and ends no request of a new run. An `Owner` drops (and counts
  `expired`) a request whose deadline has passed before its `handle` starts, and `Owner.close()` runs nothing more.
  Not in this release: requests between processes on one bus (owner announcements, claimed stamps) and bridges. A plug-in in the host's own process is held to no stamp (RISK `limit-identity`):
  run a plug-in you do not trust in its own process.
- **`may_ask` takes three arguments**: a hook set with `set_may_ask` is called as `hook(stamped_by, verb, verified)`, and
  `RequestHost.may_ask(stamped_by, verb, verified)` composes them. `verified` is True for a stamp the host wrote itself,
  that is, for an asker it carries, which in this core is every asker that reaches the hook; it is the argument an allow
  rule reads to refuse a claimed stamp once requests between processes arrive. A hook that takes other arguments raises
  when it is called, and so refuses (`not-allowed`), as a hook that raises does. The three-argument form is the 0.7
  contract.
- **The dispatch thread never waits for a plug-in's lock that another thread holds.** `disable()`, `uninstall()`,
  `upgrade()` and `resume()` end a plug-in's pending requests on the dispatch thread before they stop its run, and so
  run those requests' done-callbacks and the `may_ask` hooks there while they wait, holding the plug-in's lock; a
  holder of that lock may also wait for room in the full hand-off queue, and the code the library calls under it (a
  host callback, an in-process plug-in's `start` or `stop`) may wait for the dispatch thread too. So a call of
  `enable`, `disable` or any other lifecycle operation for a plug-in made on the dispatch thread (from a done-callback,
  a `may_ask` hook, or a bus subscriber the host's publish runs) while another thread holds that plug-in's lock is
  refused at once with `compose_plugins.lifecycle.DispatchThreadRefused` and changes nothing; the other operation goes
  on and sets the state as it would have. A call on any other thread waits for the plug-in's lock as before, until that
  operation is done, so it never sees one half done. One refusal comes after an effect, and its text and its
  `started` say so: an `enable`, `resume` or `upgrade` on the dispatch thread that has started the plug-in, whose first
  status the host did not take, and that then finds the lock held when it comes back to stop that run, leaves the run
  as it is and records no failed status. No other lock of the package is held while its holder waits for the dispatch
  thread: a caller that finds the hand-off queue full waits for room holding no lock of the host, and an in-process
  plug-in's own `stop()` is called with no lock of its run held. From the moment a stop starts to end the requests
  until its run is gone, the plug-in's verbs are `down`, so no new request is queued to the run being stopped; once
  its run is stopped, an in-process plug-in that kept its `request_link` may ask no verb through it (`not-allowed`).
  What the run's last requests get is stated for the cases the tests run, with the exceptions that are known; other
  cases are not specified. For a plug-in in the host's process that right ends at a mark: each hand-off is numbered
  as it arrives, and the stop marks that order when `stop()` returns. A request its `stop()` sends, on the thread that
  runs it or, with the hand-off queue not full, from a thread of its own that it joins, is decided under its grant
  and reaches its owner, with the stop on the dispatch thread (a hook's `disable`) or on another thread; so is one
  queued before a stop on the dispatch thread with the hand-off queue full, or sent from the stop by a thread of its
  own that still waits for room in it; and one sent through the kept link after the stop is `not-allowed`
  (`test_reqrep_lifecycle_from_the_dispatch_thread.py`).
  A plug-in in its own process takes no such mark once its run's `stop()` has returned: its right to ask ends when the
  host closes its link, which the stop does once it has reaped the child's process. The requests the child sends from
  its `stop()`, which reach the host before that close, are decided under the grant they were sent with: one, two or
  three of them (the three more than the host reads at once) with the stop on the dispatch thread and the queue full;
  one or two with it idle; two with the stop on another thread, the queue idle or full. A line written after the close by a process the child left behind that still holds
  the link is never read, and once the stop is done and the host's reader has ended, that write fails. A run whose
  `stop()` raised before it closed the link takes the mark as an in-process one does
  (`test_reqrep_child_stop_and_its_link.py`). Known exceptions, measured and not tested: what such a leftover process
  wrote before the close is read as the child's own lines are, and its requests are decided under the child's grant;
  the reader of a run that has already failed (its link broken) stops after the line it is handling, so the lines
  the link still held are dropped; and a `close()` of the host right after a stop on the dispatch thread with the
  queue full can drop lines that had reached the host before the link's close.
- **Bounded: a lifecycle call of a child plug-in on the dispatch thread while the hand-off queue is full.** When a
  hook, a done-callback or a subscriber on the dispatch thread enables or disables a plug-in that runs in its own
  process (its lock is free, so the call is allowed) while the hand-off queue is full, the child's reader or writer
  waits for room that only the dispatch thread can make, while that thread waits for them: for the child's start
  handshake up to the start bound, 15 s (measured 15.1 s), after which the plug-in ends
  `failed(no start handshake within 15.0s)`. A disable (or any stop) can take up to 5 s waiting for the child to
  exit, after which the child is killed, plus up to 2 s for the writer to end, after which the stop goes on. A child
  whose `stop()` writes more than the link holds cannot exit meanwhile, and a child killed so loses the requests it
  had not yet written (measured: a `stop()` that sends two requests of 20,000 bytes, 5.01 s, one of the two
  delivered; with the queue idle, 0.02 s and both). Every request of the host waits meanwhile. A host that wants
  neither hands such a call to a thread of its own.
- **The dispatch thread never waits for itself, in a wait the library sees.** A wait made on the dispatch thread for an
  outcome that only that thread can give, `result()` or `exception()` of a request's future that is not yet done, or an
  `Asker.ask` through a host's link (from a hook, a done-callback or a subscriber, or plug-in code it runs, such as an in-process plug-in's
  `stop()` inside a `disable` that a hook called), is refused at once with
  `compose_plugins.errors.DispatchThreadWaitRefused`: nothing is waited for, and an ask sends nothing. A done future is
  read there as ever, and on any other thread the waits are as before. The library does not see a wait made any
  other way: code the dispatch thread runs that waits for its own locks or events, that joins a thread of its own
  that waits for the dispatch thread (a `stop()` that joins a worker waiting on a request's `result()`, or, in a
  `disable` on the dispatch thread, a thread that waits for room in the full hand-off queue, so that `disable` does
  not return), or that waits with `concurrent.futures.wait`. The dispatch thread then waits as long as that code
  does, without end for a `join()` with no timeout. A log handler of the host's "hand-off is dropped" warning runs
  with no lock of the host held.
- **Limit: two hosts in one process.** The rules above hold for one host and its own dispatch thread. A process with
  two `PluginManager` or `RequestHost` objects that calls from one into the other can hang: a hook on A's dispatch
  thread that calls `B.enable` waits for B's plug-in lock (B refuses only its own dispatch thread) while B's
  `disable`, holding it, waits in its plug-in's `stop()` for a request of A; or each dispatch thread runs a lifecycle
  call or a wait of the other host. A host must not make a lifecycle call, or wait for a request's outcome, of one host
  on another host's dispatch thread; it hands such a call to a thread of its own.
- **Limit: a request whose bus publish raises.** When the host's publish of a request on `verbs/<verb>/request` raises
  (an exact subscriber there that raises), the request is not written to its owner. Measured, for a request made on a
  thread other than the dispatch thread, with its owner and the host still running, for a future of
  `RequestHost.request` and for an `Asker` through a carried link: the dispatch thread logs "a hand-off failed", the
  request gets no outcome before its deadline, and at its deadline it ends `refusal(not-delivered)`, once (2.04 s and
  2.05 s after a call with a 2 s deadline; the Asker gets it before its own give-up), and until then it counts in its
  owner's pending requests and their weight (`test_reqrep_core.py`). Known exceptions, measured and not tested: when
  the owner plug-in is disabled (`PluginManager.disable`) before the deadline, the request ends
  `refusal(not-delivered)` at once; `RequestHost.close()` before the deadline ends a future of it `timeout(taken)` at
  the close; and a `request()` called on the dispatch thread (from a future's done-callback, for example) runs there
  at once, so the subscriber's error is raised to the caller of `request()`, no future is returned and "a hand-off
  failed" is not logged, while the request counts in its owner's load until its deadline. Other cases are not
  specified.
- **`configure` validates before it stores.** A config that the plug-in's schema refuses raises `ConfigRefused` (a
  `ValueError` and a `PluginContractRefusal`) naming each field as `config:<field>`; the web manager answers 409.
  Nothing is stored or logged and a running plug-in is not touched. Before, the value was stored and the next start
  parked. A drifted plug-in is refused with `DriftRefused`, running or not. A value that is not JSON is refused
  naming the first item that isn't. `configure` never imports plug-in code into the host: a plug-in running in the
  host's process is checked with the class it already loaded, and any other in the probe child, whatever its level.
  An in-process plug-in must import in a fresh interpreter (the probe child), as `compose-plugin build` already
  requires; one that imports only with the host's runtime sys.path is refused at configure. Note: a `configure` of a
  stopped in-process plug-in starts the probe child, and holds that plug-in's operation lock for up to the probe's
  60 s timeout.
- **A refusal names its operation.** `DriftRefused` from `configure` reads `configure REFUSED`, and an entry that does
  not import is reported as that, with the error, not as drift.
- **A ComposeServer tenant manifest with a config the schema refuses** parks an installed plug-in with its
  `config:<field>` reasons, one per invalid field.
- Needs `composebus==0.1.7` (was 0.1.6), as composeio does: a plug-in's `subscribe_receipts` needs it. composebus
  0.1.7 is released (2026-12-27, tag `composebus-v0.1.7`). The version is unchanged: the released 0.6.1 needs
  `composebus==0.1.6`.
- A plug-in that calls `subscribe_receipts` on a composebus without it (PyPI's 0.1.6) gets `KernelTooOld`, naming
  composebus 0.1.7, at the call (`compose_plugins.kernel_calls`), not a bare `AttributeError`; nothing is recorded
  for `stop` to remove.
- **The plug-in list** (spec 102). `compose_plugins.plugin_list` reads the lists of the sources a host
  names (`ListSource`), marks each entry `runnable`, `blocked` or `invalid` with its reasons, and
  `PluginManager.fetch` downloads one artifact, a GitHub release asset of the entry's own repository,
  pinned by its sha256, into `<state_root>/downloads/`; the install then goes through the consent
  screen as by hand. `make_app` takes `list_sources` (a tuple, or a callable read on every request),
  `style_url`, `list_transport` and `list_environment`; the index gets a list section and two
  routes, `list/fetch` and `list/reload`. No source is built in, and with neither `list_sources` nor
  `style_url` passed every page is what it was. The class names and codes are in the README. The contract stays 0.6.
  Each request has one deadline for the whole call (connect, TLS, headers, body, redirects), so a
  slow server is cut off too; a name's addresses are tried in turn within it. Name resolution is
  outside that deadline: the system resolver bounds it, the library does not. A body that ends
  before its `Content-Length` is `unreachable`. An `unreachable` from an exception names it (`cause`, on the page and in the log). No credential or signed query is ever shown or logged by a refusal: its texts are built only from the code, addresses as `safe_url` renders them (user part, query and fragment replaced by markers; an address that does not render cleanly, or whose host is over 253 characters, replaced whole), the class name of an underlying exception, the listed fields of the standard library's own exceptions, the HTTP status code, numbers, the source's configured name and field values of the right form. A custom transport's own message is not shown, only its class name, because the library cannot tell what that text holds. The host's `style_url` is linked as given, query included; one with a user part is refused. Proxies are ignored; `SSL_CERT_FILE` and `SSL_CERT_DIR` are honoured.
  A disabled install is offered no upgrade from the list. An entry whose text cannot be written
  as UTF-8, or whose `contract` or `requires_python` has a number of more than 9 digits, is
  `invalid`; the other entries and the page are shown as usual. The version rule refuses a
  contract number of more than 9 digits as malformed.
- **The transport's deadline takes its clock and timer from one internal function**, `_deadline_clock`, so a test can drive
  the deadline from a fake clock. Not public API; no change of behaviour.

## 0.6.1 (2026-12-24)

Contract 0.6, as in 0.6.0: a plug-in and a manifest written for 0.6.0 work as they are. This release moves the composebus
pin and changes how a host puts a plug-in's messages on its bus.

- Needs `composebus==0.1.6` (0.6.0 needs 0.1.5).
- **A plug-in child's frames enter the host bus stamped.** The host attaches one transport per plug-in in its own process,
  `PluginTransport` (kind `plugin`, id `plugin-<domain>`, no actuation consent), and puts each frame of the child on the
  bus with composebus's `publish_entry` under that id: the frame takes the whole local publish path as before (publish
  whitelist, post-publish hooks, message log, global connectors), and every local delivery reads `arrived_via
  "plugin-<domain>"`, so an actuation guard does not take it for the host's own. The guard refuses it, so a plug-in's
  message never drives a protected name on that bus. `apply_to_bus` now takes only a `plugin:<name>` source; the child
  replays the host's frames with `replay_in_child`.

## 0.6.0 (2026-12-05)

Contract 0.6. Plug-ins of contract 0.1 to 0.5 run on as they are, and neither `resume` nor an update that asks for no more
brings a new question. It needs `composebus==0.1.5` (0.5.4 needs 0.1.4).

### Added, for plug-in authors

- **Notices.** A notice says what is pending for somebody: 2 mails, 1 question, a full disk. It is a STATE message named
  `notice/<audience>/<kind>`, and `operator` is the person. The new package `compose_plugins.peers` has three base
  classes. An `Emitter` repeats the whole state on a period, so nothing is lost when a listener starts late. A `Collector`
  hears the names that it lists and tells each item once: an urgent one at once, others at their age, as one short line.
  It keeps the items of a source that has gone offline and marks them "as of". A `Watchdog` reports such a source, once for
  each outage. `help(compose_plugins.peers)` has an example that runs.
- **The manifest key `notices`**, which a plug-in in its own process needs to send or read them:
  `{"publishes": ["mail"], "subscribes": ["notice/operator/*"]}`. Each entry has its own line in the consent. What isn't
  named there doesn't get through.
- **The manifest key `tab`**, beside `ui`: `{"after": "decisions", "badge": "mail"}` asks for a tab below one of the host's
  pages, with the number of your notices of that kind.
- **`ui.home_network`**, the reason why your page should open from other devices in the home network. If the operator
  agrees and the host offers it, the plug-in has `ui_home` before `start`: `{"host": "<IPv4 address>", "token": "<text>"}`,
  else None. The host must give an address that other devices can open: `0.0.0.0`, a loopback address, a multicast
  address or `255.255.255.255` refuses the start and says why.
- **`data_dir`** is set before `start`: the full path of the folder that is the plug-in's own. It stays the same after an
  update. The library doesn't make the folder.

### Added, for hosts

- `PluginManager(host, host_kinds=..., queue_limit=1000, queue_bytes=64 MiB, write_timeout_s=300.0,
  audiences_limit=64)`, and the same limits for `runner.SubprocessPlugin`. `host_kinds` are the kinds of notices
  that the host sends itself. Each kind has one owner: an install or an update that declares the kind of the host or of
  another installed plug-in is refused, naming the owner.
- `PluginManager.link_counts(domain)`: how many states were replaced, events dropped and messages refused in this run.
- `PluginManager.tab(domain)`: the tab that the plug-in asks for, or None. The host draws it.
- `Host.notices_wake`: set it to False when a notice of a plug-in never wakes an idle agent; the consent then doesn't say
  that it can. `Host.ui_home(domain)`: the address and a new token for a page at home; the default gives None.

### Changed

- **A host no longer waits for a plug-in in its own process.** Each has a queue and a thread that writes to it. When
  `queue_limit` messages wait, only the newest state of each name is kept, and after that new events are dropped. Until now
  the sender waited, and with it the host's clock and all other plug-ins. So a plug-in that is slow for long can miss
  events. The queue is also full when the lines that wait pass `queue_bytes` (64 MiB). A STATE of a name that doesn't
  wait goes to the end all the same, up to twice `queue_limit` lines and twice `queue_bytes`; above that it takes the
  place of the oldest STATE that waits, which is removed and counts as a state replaced.
- **A message of a plug-in's process may weigh at most 64 KiB decoded**, a count of memory and not of bytes: a notice of
  256 KiB that is a list of `{}` is held as 6 MiB, and the host bus keeps 1,000 messages and the last value of each
  name. The weight is an upper bound of what the parse holds on every supported Python (3.10 to 3.14: a text that is
  not ASCII is priced at its largest header and 4 bytes a character), checked before anything is kept or published: on
  the raw line, by a count of four bytes at C speed (a line of 16 MiB of `[]` costs a count, not a parse) and by a
  scan for a run of more than 32 digits (an integer of thousands of digits costs a quarter of a second of the GIL
  to parse; this holds inside a text too: a notice or an event whose text has 33 or more digits in a row is refused
  and counted in `heavy["prescan"]`, so write a long number in groups), and exactly on what the parse made. A refused
  message counts in `publishes_refused` and `heavy`, is logged once a minute, and the plug-in runs on. So the log of
  the host bus holds at most 1,000 x 64 KiB = 62.5 MiB of them (about 66 MiB with what is around each message). This
  is the rule for an event as well: a message over 64 KiB decoded is refused. A right frame of a notice weighs about
  31 kB at the most. Measured on 49 shapes each sized to just under the
  limit, the worst held-to-estimate ratio is 0.9996 on Python 3.9 to 3.11 and 0.9994 on 3.12 to 3.14 (3.9 is outside
  the supported range, `requires-python >= 3.10`, and gave the same figures as 3.10), so it never passes 1.0; and the
  longest stall of the host on the worst line shape (3,800 integers of 4,300 digits) is 13 to 16 ms, where it was about
  260 ms before.
- **A line from a plug-in's process longer than 16 MiB ends it**, with the status `failed(protocol: line too long)`;
  the host doesn't hold more of it.
- **One plug-in reaches at most `audiences_limit` (64) audiences with one kind of notice in a run.** A notice to
  another audience is refused and counted in `publishes_refused`, with one log line a minute for the kind.
- **What a sender gives is held within limits, each counted in `counts()` when it is hit.** A Collector clamps a
  sender's numbers on the way in and counts such a frame as `clamped`: `period_s` into 0.5 s to 3,600 s, `validity_s`
  and an item's `after_s` to at most 30 days (`validity_s` stays at least three of the clamped periods), `total` to at
  most 1,000,000; only the clamped numbers are used. It holds at most `names_limit` (1,000) names and `emitters_limit`
  (1,000) emitters, not counting those in `expects`. A frame under a new name above the limit, if nothing else refuses
  it, takes the place of the silent name (no frame for three of its periods) that has been quiet longest, which is
  forgotten with its items (`names-dropped`); if no name is silent, the frame is refused (`too-many-names`). A frame
  of a new emitter above its limit takes the place of the emitter silent longest, if it has been silent past its
  forgetting time (three clamped periods and 300 s); that one is forgotten with its items (`emitters-evicted`), else
  the frame is refused (`too-many-emitters`). A name without items that has had no frame for a
  day is forgotten, so the limit frees again; so is an emitter not in `expects` that holds no item once its last frame
  is three of its periods and the outage timeout (300 s) old, 3 hours and 5 minutes at most (a Collector that was away
  first waits one more of its periods), with its condition. Between two steps at most four frames of a name wait, the
  last heard, and four times `names_limit` in all; above that the oldest heard goes (`inbox-dropped`). A Collector now
  reads a frame in the sender's thread, looking at 256 KiB of it at most, and keeps only what it read: a text over its
  limit (`instance` 33 characters, `emitter` and `kind` 32, `audience` 64, the name 104, `fragment` 40, an item's `id`
  128 and `text` 60, `as_of` and `since` 24) makes the frame a `bad-frame`, counted at once, of which nothing is kept
  or used as a key. An audience
  with eight open tickets gets no new digest until one is answered or `ticket_s` has passed, and a step offers at most
  32 digests: the next goes on with the audiences after the last one served. There are at most 200 marks for a name
  and 20,000 in all; above that the oldest go (`marks-dropped`): of a name the mark touched least lately, and for all,
  those of the name touched least lately. Its item may be told again. A mark of an item that its name no longer sends
  goes once the item has been out of its frames for more than a day, also while the name speaks; a frame and a step
  change only the marks they touch, and a step saves only when one changed. All digests of a step share one read-only
  mapping of the conditions. A step and a digest cost time in proportion to what is held. The test
  `test_bounds_fuzz.py` drives 1 to 64 random senders that break these rules, with every text at its limit and over
  it and emitters that hold an item and fall silent, through a Collector and through the host. It checks each limit
  and the time of a step after every step, the memory after the sends and after each step, and the peak of each hear
  and step with the largest fields; `test_bounds_faults.py` takes each cap and clamp out, one at a time, and wants it
  red. It measures what it names; it does not show that nothing else grows.
- **A status in a plug-in's own words is cut to 1,000 characters**, such as the reason of `degraded(...)`; and of the
  error output of a plug-in's process that has ended at most 64 KiB is read, without waiting for a process that it
  started and that keeps the output open. A message put into a full queue costs the same however many wait, but for
  one pass through the queue after a name was put twice while it wasn't full.
- **A notice frame larger than 256 KiB is refused as `bad-frame`**: by the host, which counts it in
  `publishes_refused` and logs it, and by a Collector, which counts it in `counts()`. A refused name is kept in
  `refused_frames` and logged cut to 200 characters.
- **An Emitter whose wall clock is outside the years 2000 to 2200 sends nothing**, since every reader refuses such a frame:
  it logs that at most once a minute and counts each round and goodbye not sent in its new `counts()` as
  `clock-out-of-range`. A board whose clock isn't set yet reads 1970.
- **A notice frame whose `as_of` or `since` lies before 2000 or after 2200 is refused** as `bad-frame`, also in the
  Emitter's check of its own frame: an item with such a `since` makes that audience's frame `unreadable`.
  `format_line` raises only for a `limit` below 60: a time that the zone can't show is written in UTC, as `(as of 00:00Z)`.
- **A plug-in that takes nothing from a waiting message for `write_timeout_s` is ended**, with the status
  `failed(link broken: nothing read for 300s)`. `resume` starts it again.
- What a plug-in may not publish, and an event that was dropped, gives a warning in the log of `compose_plugins.runner`, at
  most once a minute for each name. `refused_frames` keeps the first 100 of a run.
- The library sets the attribute `data_dir` before `start` only on a plug-in that has no value of its own of that name
  (none, or None); one that made an attribute of that name keeps it. `ui_home` is set only for a plug-in that declares
  `ui.home_network`; any other keeps what it made of that name.
- **`Host.data_dir(domain)` is now asked at every `enable` and `resume`**, also for plug-ins of contract 0.1 to 0.5. A
  host whose `data_dir` raises, or gives no path, now refuses to start them. A relative path is made full at that moment,
  from the working directory of the host process, so give a full one.
- **The `emitter` of a notice frame is the sender's own word, not proven.** A plug-in that may send a notice of any kind
  can name another's emitter, so a Collector can't tell two senders that use one name apart, and a `Watchdog` of the
  host's own emitters can be fooled by a plug-in that is allowed notices: a `stopping` frame under the name of one of
  them opens an outage that isn't there, `ok` frames under it hide one that is. Let a Watchdog expect only emitters whose
  senders you trust.
- A manifest that states contract 0.5 or older and has `notices`, `tab` or `ui.home_network` is refused, naming the key and
  0.6.
- `runner.SubprocessPlugin` is a dataclass. Its arguments and checks are the same, and its `repr` shows no configuration.
- Two more long functions are split into named steps (the child runner's `main` and the check of `bus`). Nothing changes
  for a caller.

### Fixed

- **Two operations on different plug-ins at the same moment could fail or lose an install record.**
  `InstallStore.put` now holds a lock from the reading to the writing. It covers the threads of one process, not two
  processes on one folder.

- **The in-process health poll no longer ends on one exception.** A failing `on_status` in the host's callback ended the
  poll thread; the failure is now logged and the next poll runs. The same holds for the health poll of a plug-in that runs
  in its own process: one failed `health_reason` (or a failed send) used to end health reporting for the life of that
  process, and now the failure is logged (the first with its traceback, then at 2, 4, 8 ... in a row) and the poll goes on.
  `compose_plugins.runner.survive_poll` is the one guard of this package for both.

### Before you go back to 0.5

Once the operator has agreed to a plug-in with `notices`, `tab` or `ui.home_network`, a 0.5 library can't read
`consent.jsonl` any more, also after that plug-in is uninstalled. `resume` still works there, but `configure`, `enable`,
`disable`, uninstalling and an update without a question are refused for every plug-in. Keep a copy of the state folder
from before the first such install.

## 0.5.4 (2026-12-05)

### Changed

- Requires `composebus==0.1.4` (was 0.1.3). Its process clock no longer stops when the computer's time is set back.
  After that, the values of `_bus/time` can repeat or go down while the ticks go on, so a plug-in must not measure an
  interval with them. `python/composebus/CHANGELOG.md` has the whole list.
- Five long functions are split into named steps (`render_consent`, the install log's two checks, the page router and
  the child runner's `main`). Nothing changes for a caller. A traceback can show other line numbers and one more frame.

### Fixed

- **On Linux, a plug-in process that ends early is reported with its own reason.** When the
  process ended before it had read everything the host sent, the status was
  `failed(reader error ConnectionResetError: ...)`, even when the host had asked it to stop. It is
  now the exit code or signal and the process's last line on stderr, as on macOS.

## 0.5.3 (2026-12-04)

### Added

- **`PluginManager.resume(domain)` starts a plug-in the operator already enabled.** A host
  that restarted calls it, one domain per call, and gets the status back as `enable` does.
  The record must say `enabled`; any other state raises `TransitionRefused` naming it.
  `resume` runs the checks `enable` runs (isolation level, import or probe, drift, the
  configuration, the `ui` port the host assigns) and asks for no consent. It writes nothing:
  `installs.json`, `installs.jsonl`, `consent.jsonl` and the stored configuration are byte for
  byte the same afterwards (Python's bytecode caches do not count). A plug-in already started
  in this manager is left alone and its status returned; a run that is there but `stopped`
  or `failed` is cleared and started again. Two calls at once start one process. A start that
  fails for a reason that lies with the plug-in or the checks (drift, an import or probe error,
  a refused or missing port, an exception or `SystemExit` in `start`) does not raise. The library stops what it
  started (the runner, the run, its subscriptions); what the plug-in's own `start` began
  before it raised stays the plug-in's to end, as with `enable`. The record stays `enabled`,
  `status()` is `failed(<reason>)` and the host hears it through `publish_status`; a bad
  configuration gives `parked(...)` as before. The library never retries: the host may call
  `resume` again (not from inside its own `publish_status`), and `disable` works after a failed
  one. The contract stays "0.5"; `enable`, `upgrade` and
  `disable` behave as before, and `ALLOWED` and `OPERATIONS` do not change.

## 0.5.2 (2026-11-30)

### Changed

- Requires `composebus==0.1.3` (was 0.1.2), to stay on the in-tree kernel. A minor, additive kernel change; no
  compose-plugins code changes.

### Added

- **A new install-log finding, `snapshot-changed-without-event`.**
  `install_log_findings()` reports a record in `installs.json` whose `event_seq` names an
  event of `installs.jsonl` but which no longer says what that event did: its `state`
  differs from the event's `to_state`, its `version` (`last_version` once uninstalled)
  from the event's `version`, or its `manifest_sha256` from the event's. That is a snapshot
  that changed with no event logged, for example after compose-plugins 0.1.0 (which has
  no install log and keeps the `event_seq` key when it rewrites a record) enabled,
  disabled or upgraded a plug-in, or after a hand edit. The finding carries the domain and
  the `seq` the record points at, and its message names the fields that differ. Like every
  finding, it is reported and never repaired or blocking. The package version is
  unchanged.

## 0.5.1

Clarifies how a plug-in's `ui` is served. The contract stays "0.5": no manifest field,
schema or version table changes, and a manifest that validated under 0.5.0 validates the
same under 0.5.1.

### Added

- **The UI is served by the plug-in's own runner process.** For a plug-in that declares
  `ui` and runs at the subprocess level, the host assigns the port and the runner is
  started with the `port_arg` words added, every `{port}` replaced by that port. The
  runner reads those words back against the `port_arg` template and sets `self.ui_port`
  (an `int`) on the plug-in before its `start` runs. If the words do not match, or the
  number is not from 1 to 65535, the start fails with "ui port not recovered". The
  plug-in binds exactly that port on 127.0.0.1; if the bind fails, the start fails and
  the plug-in shows `failed(...)`. A plug-in that declares no `ui` gets no `ui_port`
  from the library; read it with `getattr(self, "ui_port", None)`.
- **`Host.assign_ui_port(domain)`**, an optional member. Its default finds a free
  loopback port without listening on it. A host that keeps a port table overrides it.
  The value must be exactly an `int` from 1 to 65535: a bool, a string, a float, `None`,
  0, 65536, -1, and an `IntEnum` or any other `int` subclass are all refused, naming
  `assign_ui_port` and the value. The check runs at every launch (enable, restart and
  upgrade) before that operation records anything.
- **The operator's decline comes first.** An upgrade the operator declines asks the host
  for no port, whatever the host would have returned, and writes its one decline entry
  (plus its one refused consent line when the upgrade needed consent). An accepted
  upgrade asks for one port, after that decision and before the consent gate.
- **The runner reads its own options by name.** An unknown option before the runner's own
  options, or any other word before the port words, fails the start naming that word; it
  is never taken as part of the port words. A `port_arg` such as `--fd {port}` or
  `-h {port}` therefore works.
- **The port words leave the plug-in's `sys.argv`.** The runner removes them before any
  plug-in code runs; the runner's own words stay.
- **`PluginManager.ui_port(domain)`** returns the port assigned to the plug-in's current
  runner, or `None` (not running, no `ui`, in-process). A host that keeps the default port
  assignment reads the port it must probe from it. It only reads; a domain that is not
  installed is refused, naming it.
- **`PluginManager.ui_state(domain)`** returns `"none"` (no `ui` declared),
  `"not-running"`, `"running"` or `"unavailable-inprocess"`. It reads the level stored
  with the install (the level the plug-in actually ran at, else the level consented to),
  never calls the host, and only reads. A domain that is not installed is refused.
- **The UI lives exactly as long as the runner.** Stop, disable, uninstall, upgrade and a
  crash each end the runner, so no listener is left on the port. A restart gets a fresh
  port.
- **At the in-process level there is no UI.** `ui_port` is `None`, nothing is started or
  bound by the library, and the plug-in otherwise runs as usual.

### Unchanged

- The library still does not open the UI's port, connect to it or check that it answers.
  Probing a declared `health_path` and showing an unhealthy or unavailable UI are the
  host's job.
- The link between the host and a plug-in's runner is still an inherited local socket pair.
  The conformance script's "no network sockets" check applies to plug-ins without `ui`
  (every conformance fixture); a runner that serves a `ui` holds exactly one more socket,
  its listener on 127.0.0.1.

## 0.5.0

Implements the Shared Plug-in Contract v0.5 (ComposeIO spec 95, section 21,
`[CXC-PC-V05-BASIS]`; base: compose-plugins 0.4.0, composeio main 028cb64). Contract 0.5 is
an additive MINOR over 0.4 that adds ONE optional manifest field, `ui`, and changes nothing
else. `HOST_CONTRACT` is `"0.5"`: the library reads manifests that state 0.1, 0.2, 0.3, 0.4
or 0.5 and refuses a newer MINOR (`"0.6"`) naming both versions. A 0.4 library refuses a 0.5
manifest, so a plug-in that declares a UI is never installed where the declaration would be
ignored.

### Added

- **`ui`**, an optional top-level object in which a plug-in says once, for every host, how
  its UI is reached. It holds `port_arg` (required: the command-line words a host adds when
  it starts the plug-in's UI, as a string split on spaces and tabs with no quote handling,
  or as a non-empty list of non-empty strings; at least one word must contain the literal
  `{port}`, which the host replaces with the port it assigns), `ui_path` (required: a path
  that starts with `/`) and `health_path` (optional: a path that starts with `/`). Any other
  key inside `ui` is refused. A host builds the address as `http://127.0.0.1:{port}{ui_path}`.
  The field is valid only in a manifest that states `contract: "0.5"`; a "0.1" to "0.4"
  manifest that carries it is refused naming `ui` and "defined from contract 0.5". Every
  refusal names the field, for example `ui.port_arg`. The library records and exposes the
  value (`Manifest.ui`, a copy as the author wrote it, or `None` when absent; the web manager
  shows it on the installed plug-in's page) and never starts the UI or checks that it
  answers. It is not a grant: it adds nothing to the granted set or the consent content,
  and `manifest_sha256` stays the digest of the shipped bytes.
- **Agreement with the host's own section.** If the installing host's own section
  (`hosts.<name>`, the one passed to that host's validator) repeats `port_arg`, `ui_path` or
  `health_path` from `ui` with a different value, the manifest is refused, naming the field
  (`hosts.<name>.<key>`) and the host. The same value is accepted, and a `port_arg` written
  as a string and as a list agrees when the words are the same. Only the installing host's
  own section is compared; another host's section is not read.
- **`manifest-0.5.schema.json`**, reporting `x-compose-plugins-contract: "0.5"`: the 0.4
  schema plus the optional `ui` object. The 0.1 to 0.4 schema files are byte-identical to the
  ones compose-plugins 0.4.0 shipped.
- `FIELDS_FROM_0_5`, `UI_KEYS` and `ui_port_arg_tokens` (in `compose_plugins.manifest`).

### Changed

- The 0.3 and 0.4 features (`capabilities`, `warnings`, the grant-free config advisory, the
  host policy hook, and `may_not_embed`) apply to a manifest that states that contract or a
  later one, as the 0.3 freeze rule says. `may_not_embed` may now sit beside `ui`: when it is
  `true` a host opens the declared UI in a separate window.
- An upgrade whose only change in the manifest (besides `version` and `contract`) is `ui`
  calls no consent gate and writes no consent record: the port is on the loopback address and
  the host assigns it. An upgrade that also widens a grant is gated by that other change.
- **`Host.ui_exposure`** (new, optional): `"loopback"` (default) or `"beyond-loopback"`.
  A host that exposes plug-in UIs beyond loopback must set `Host.ui_exposure` to
  `"beyond-loopback"`: that means any non-loopback bind, a LAN or tailnet address, or a proxy
  or tunnel that makes a UI reachable off the machine. The library cannot see the network, so
  the declaration and its truth are the host's. On a beyond-loopback host, adding, changing
  or removing `ui` in an upgrade asks for consent once, together with any other trigger (a
  `port_arg` written as a string and as an equal list is not a change), and the consent
  content shows the declared `ui` (or "none declared") at install and at every upgrade; the
  granted set is unchanged. On a loopback host nothing changes. Only the exact lowercase
  strings are accepted: any other value is refused when the library is constructed with the
  host, naming `ui_exposure`, and nothing is written.
- On a beyond-loopback host, an accepted consent line for a plug-in that declares a `ui`
  gains the optional key `ui_exposure: "beyond-loopback"` (omitted on a loopback host, for a
  plug-in with no `ui`, and on every refusal line). `ui_exposure_findings(host)` (also
  `PluginManager.ui_exposure_findings()`) returns, ordered by domain, each installed plug-in
  whose stored manifest declares a `ui` and whose latest accepted consent line lacks that
  key (empty on a loopback host), and the web manager index shows the findings like the
  install-log findings. A host must keep such a plug-in's UI loopback-only until it is
  consented to. There is no consent-only re-confirm: on a beyond-loopback host an upgrade
  whose new manifest declares `ui` asks for consent once when the plug-in is in the findings,
  even if `ui` did not change, and that consent clears it; a refused upgrade leaves it listed.
  The installed record has no separate `ui` key: an upgrade compares against the stored
  manifest, which 0.4.0 also keeps current.
- `Host.ui_exposure` may be declared as a class attribute or passed to `Host(...)`; the value
  in effect is checked when the library is constructed with the host.
- Conformance script: the negative control for a newer MINOR now sends "0.6" (the host's
  MINOR plus one), so a 0.5 host is not sent a manifest it accepts.

### Rolling back to 0.4.0

Measured, not assumed. State roots were written with compose-plugins 0.5.0 (a host named
`testhost`; the hello-world fixture stating contract 0.5 with `ui` `{"port_arg": "--port
{port}", "ui_path": "/ui", "health_path": "/health"}`), once on a loopback host and once on a
beyond-loopback host. Then the released compose-plugins 0.4.0 from PyPI, in a throwaway virtual
environment, was run against each state root with the same host class: read the state and the
record, enable, disable, uninstall, read the consent store.

On a LOOPBACK host's state root, 0.4.0 does everything without complaint:

```
read state: OK -> 'installed'
read record: OK -> {'version': '1.0.0', 'state': 'installed', 'manifest_sha256': '253fe07d...', 'manifest.ui': {'health_path': '/health', 'port_arg': '--port {port}', 'ui_path': '/ui'}}
enable: OK -> 'running'
read state after enable: OK -> 'enabled'
disable: OK -> 'stopped'
read state after disable: OK -> 'disabled'
uninstall: OK -> {'domain': 'hello_world', 'event_seq': 4, 'last_version': '1.0.0', 'state': 'uninstalled', ...}
read consent store: OK -> ['granted']
read state after uninstall: OK -> 'uninstalled'
```

On a BEYOND-LOOPBACK host's state root, whose consent line carries `ui_exposure`, 0.4.0
reads the state and the record but cannot use the consent store, so it cannot enable or
uninstall (nothing is changed when it refuses):

```
read state: OK -> 'installed'
enable: RAISED compose_plugins.errors.InstallLogRefused: install log REFUSED: an event could not be appended to .../installs.jsonl (ConsentRefused); nothing changed
read state after enable: OK -> 'installed'
disable: RAISED compose_plugins.lifecycle.TransitionRefused: disable REFUSED for 'hello_world': it is 'installed'; disable is allowed only from ['enabled']
uninstall: RAISED compose_plugins.errors.InstallLogRefused: install log REFUSED: an event could not be appended to .../installs.jsonl (ConsentRefused); nothing changed
read consent store: RAISED compose_plugins.errors.ConsentRefused: consent store .../consent.jsonl line 1 is unreadable: consent record REFUSED: keys must be exactly ['domain', 'version', 'manifest_sha256', 'granted', 'decided_by', 'decided_at', 'host', 'decision'], plus optionally ['eula_sha256', 'acknowledged_warnings'] (got [... 'ui_exposure' ...]; unknown key(s) ['ui_exposure'])
```

So a host that declared `beyond-loopback` and then rolls back to 0.4.0 must first take the
`ui_exposure` key out of its consent lines (the consent store is append-only, so this is an
operator action, not something the library does). A loopback host rolls back cleanly. While
rolled back, nothing shows or acts on `ui`, and 0.4.0 still refuses to install or upgrade to
a manifest that states 0.5.

### Compatibility

- Manifests that state 0.1 to 0.4 validate, hash and install exactly as under 0.4.0: the
  same refusals naming the same fields, the same granted set, the same `manifest_sha256`. The
  hello-world fixtures are unchanged, byte for byte.
- The only 0.4.0 test assertions that no longer hold are the ones about the library's own
  contract constant ("0.4"), about "0.5" being refused, the next-minor input of the
  conformance negative control, the page footer's contract version, and the field-set pins
  (which now have the one added field).

## 0.4.0

Implements the Shared Plug-in Contract v0.4 (ComposeIO spec 95, section 20,
`[CXC-PC-V04-BASIS]`; base: compose-plugins 0.3.0, composeio main bd79b21). Contract 0.4 is
an additive MINOR over 0.3 that adds ONE optional manifest field and changes nothing else.
`HOST_CONTRACT` is `"0.4"`: the library reads manifests that state 0.1, 0.2, 0.3 or 0.4 and
refuses a newer MINOR (`"0.5"`) naming both versions. A 0.3 library refuses a 0.4 manifest,
so a plug-in that needs the new field is never installed where it would be ignored.

### Added

- **`may_not_embed`**, an optional top-level boolean (default false). A plug-in sets it to
  `true` to say that its app must not be embedded in a host's own UI; a host that embeds
  plug-in apps then opens that plug-in's app only in a separate window. The field is valid
  only in a manifest that states `contract: "0.4"`; a "0.1", "0.2" or "0.3" manifest that
  carries it is refused naming `may_not_embed` and "defined from contract 0.4", and a value
  that is not a JSON boolean is refused naming the field. The library records and exposes
  the value (`Manifest.may_not_embed`, `False` when absent; the web manager shows it on the
  installed plug-in's page) and never verifies it. It is not a grant: it adds nothing to the
  granted set or the consent content, and `manifest_sha256` stays the digest of the shipped
  bytes.
- **`manifest-0.4.schema.json`**, reporting `x-compose-plugins-contract: "0.4"`: the 0.3
  schema plus the optional boolean `may_not_embed`. The 0.1, 0.2 and 0.3 schema files are
  byte-identical to the ones compose-plugins 0.3.0 shipped.
- `FIELDS_FROM_0_4` (in `compose_plugins.manifest`) names the fields defined from 0.4.

### Changed

- The 0.3 features (`capabilities`, `warnings`, the grant-free config advisory and the host
  policy hook) apply to a manifest that states 0.3 or later, as the 0.3 freeze rule says.
- An upgrade whose only change in the manifest (besides `version` and `contract`) is
  `may_not_embed` calls no consent gate and writes no consent record: the field is
  presentation, not reach.
- Conformance script: the negative control for a newer MINOR now sends "0.5" (the host's
  MINOR plus one), so a 0.4 host is not sent a manifest it accepts.

### Compatibility

- Manifests that state 0.1, 0.2 or 0.3 validate, hash and install exactly as under 0.3.0:
  the same refusals naming the same fields, the same granted set, the same `manifest_sha256`.
  The hello-world fixtures are unchanged, byte for byte.
- The only 0.3.0 assertions that no longer hold are the ones about the library's own contract
  constant ("0.3"), about "0.4" being refused, and the 0.3 field-set pin (which now has the
  one added field).

## 0.3.0

Implements the Shared Plug-in Contract v0.3 (ComposeIO spec 95, section 18,
`[CXC-PC-V03-BASIS]`; base: compose-plugins 0.2.0, composeio main 058d40c9).
Contract 0.3 is an additive MINOR over 0.2 that FREEZES the manifest schema
(`[CXC-PC-V03-MANIFEST-FROZEN]`). `HOST_CONTRACT` is `"0.3"`: the library reads
manifests that state 0.1, 0.2 or 0.3 and refuses a newer MINOR (`"0.4"`) naming both.

### Added

- **Declared `capabilities` and `warnings`** (optional manifest fields, valid only in a
  manifest that states `contract: "0.3"`; a "0.1" or "0.2" manifest that carries either is
  refused naming the key and "defined from contract 0.3"). `agent-messaging` is the one
  defined token; a well-formed undefined token is accepted and shown. A declaration is
  never enforced or verified.
- **`manifest-0.3.schema.json`**, reporting `x-compose-plugins-contract: "0.3"`. The 0.1 and
  0.2 schema files are byte-identical to the ones compose-plugins 0.2.0 shipped.
- **A grant-free config advisory**: for a manifest that states "0.3" the validator adds
  `Manifest.advisories` (a tuple of `Advisory(code, field, message)`), one
  `config-grant-bearing` advisory per property of `config_schema` whose name tokens or
  `format` look grant-bearing. It never refuses; the consent content shows one line per
  advisory; `compose-plugin build` prints them. A structural author aid, not enforcement.
- **`Host.policy(view) -> HostPolicy`** (optional, base class returns no warnings and no
  refusal): host-required warnings keyed on declared capabilities, and refusal by policy
  (`PolicyRefused`). It is called at prepare and again inside `install` and `upgrade`, and
  fails closed (a raising hook refuses naming the exception class only).
- **Warning acknowledgement**: each warning (the plug-in's, then the host's) has its own
  acknowledgement; `install` and `upgrade` take `acknowledged_warnings` (acknowledgement key
  `<source>:<id>` to the sha256 of the text shown); a bad mapping raises
  `WarningAckRefused` before the gate. The consent record gains one optional key,
  `acknowledged_warnings` (a list of `{id, sha256}` sorted by id, only on a granted record
  whose prompt carried warnings).
- **Consent triggers**: the gate runs at install, and at an upgrade that widens, changes the
  EULA, or adds or changes a capability token or a warning (`declarations_change`, by text
  sha256; a removal is never a trigger). Enable, disable, configure and uninstall take no
  gate. The install record gains `capabilities` and `warning_digests` (omitted when empty).
- **The lifecycle record**: `installs.jsonl` entries carry `operator`, `result` and
  `consent_id` (the sha256 of the consent record's line), and an `uninstall` entry carries
  `data`. New event names `configure` and `decline`. `operator` is a new keyword-only
  argument (default None) of `configure`, `enable`, `disable` and `uninstall`; the web
  manager passes the authenticated identity on every state-changing route. The `configure`
  entry is written ahead of the config write and never carries a config value.
- **Uninstall keeps or deletes the plug-in's data folder**: `Host.data_dir(domain)` (default
  `<state_root>/data/<domain>`) and `uninstall(..., delete_data=False)`; the web confirm screen
  offers keep (default) or delete. A preflight refuses `delete` (and the whole uninstall)
  for a symlink, a symlink component below the state root, a path outside the state root, a
  non-directory, or a folder that is or contains the install root, the config store, a store
  file or the plug-in's code.
- **`OperatorDeclined`, `PolicyRefused`, `WarningAckRefused`** (subclasses of
  `PluginContractRefusal`).
- Conformance script: NC9 (a non-widening upgrade with `accepted=False` stops, one `decline`
  entry) and NC10 (a grant-bearing config property draws a named advisory and is not
  refused); NC3 still sends the host's MINOR plus one (now "0.4").

### Fixed

- **Refusing a non-widening upgrade still upgraded**: in 0.2.0 an upgrade that did not widen
  and kept the EULA proceeded whatever the operator chose (a click on "Refuse" upgraded the
  plug-in). A refuse now always stops: with no gate, `accepted=False` raises
  `OperatorDeclined` before any side effect and writes a `decline` entry. The web manager
  labels that screen "Upgrade" and "Cancel", counts a decision as accepted only when
  `decision` is exactly one value that is `accept` or `upgrade`, and answers a cancel with a
  redirect to the plug-in's detail page.

### Behaviour that differs from 0.2.0 (read before upgrading a host)

- `upgrade(..., accepted=False)` on an upgrade that needs no gate used to proceed; it now
  raises `OperatorDeclined`. A caller that passed `accepted=False` meaning "no consent was
  asked" must pass `accepted=True`.
- `install` or `upgrade` with `accepted=False` no longer calls the host's consent gate
  (`CXC-PC-V03-RULING-REFUSE-BEFORE-GATE`): the refusal is recorded as a `refused` consent record plus one
  `decline` entry and raises `ConsentDenied`. A gate that waits for a person is asked only
  for an accept. `acknowledged_warnings` is checked before the gate, and only for an accept.
- `Host.policy` is called only for a manifest that states "0.3" (`CXC-PC-V03-RULING-POLICY-SCOPE`).
- The gated consent screen's buttons read "Accept" and "Refuse" (values unchanged).
- `configure` now appends a lifecycle entry; a refused gate now appends a `decline` entry.
  The 0.2 statement that those write no event is superseded (`[CXC-PC-V03-LIFECYCLE-RECORD-COMPAT]`).
  `install_log_findings()` does not treat `configure` or `decline` entries as snapshot
  writes, so they never show as an unreflected event.
- The web manager's page footer reads `contract 0.3`.
- A blank, multi-line or over-long `operator` is refused with `InstallLogRefused` before
  any side effect.

### Changes after independent review (2026-11-28)

- **`CXC-PC-V03-RULING-DATA-DELETE-SCOPE`**: `delete_data` also refuses (the whole
  uninstall, nothing changed) a data folder that is, contains or lies inside the install
  root, the config store or a state file, or the data folder of any OTHER domain the host
  knows (its record or its install log). A folder that is or contains `<state_root>/data`
  (the parent of every plug-in's default folder) is refused too. The default
  `<state_root>/data/<domain>` always passes.
- **`CXC-PC-V03-RULING-DATA-DELETE-ORDER`**: the data folder is renamed (in place,
  atomically) to `<state_root>/data/.deleting-<domain>-<seq>` before anything else changes;
  the code, config and snapshot follow as for keep; the staging folder is removed last. A
  failed rename aborts with nothing changed; a failed removal leaves a succeeded uninstall
  and an `install_log_findings()` finding of kind `staged-data-left`.
- **`CXC-PC-V03-RULING-REFUSE-BEFORE-GATE`**: see "Behaviour that differs". A
  library `upgrade` with `accepted=False` always raises `OperatorDeclined`
  ("upgrade of '<domain>' <version> DECLINED by the operator; nothing changed"), gate or no
  gate (it is still a `ConsentDenied`, so a 0.2 caller that catches that keeps working); an
  `install` with `accepted=False` still raises `ConsentDenied`. A refuse checks neither
  `consented_eula_sha256` nor acknowledgements. A decline entry after a refused gated call
  carries `consent_id` = the sha256 of the refused consent line; the no-gate decline carries
  null.
- **Empty acknowledgements**: an empty `acknowledged_warnings` mapping counts as none.
- **`CXC-PC-V03-RULING-POLICY-SCOPE`**: see above.
- **`CXC-PC-V03-RULING-TOKENIZER`**: grant-name tokens split at `_`, `-`, `.`, spaces,
  each lower-to-upper boundary and each upper-to-upper-then-lower boundary, THEN are
  lower-cased: `IPAddress` gives `ip`, `address`; `URLBase` gives `url`, `base`.
- **`CXC-PC-V03-RULING-BUTTON-LABELS`**: "Accept"/"Refuse" and "Upgrade"/"Cancel".
- **`CXC-PC-V03-RULING-CONFORMANCE-NC9`**: NC9 also checks that the stored config is
  byte-identical, the status is `running`, and `consent_basis` and `consent_id` are unchanged
  (the decline entry carries none; earlier entries are unchanged). It covers the web half too:
  the no-gate upgrade answered with Cancel and Refuse through the web manager gives a 303 to
  the detail page, with nothing changed.
- A web accept with a warning unticked answers 409 with the consent screen again and each
  unticked warning named.

### Compatibility, measured

A state root written by this library, read by the RELEASED compose-plugins 0.2.0
(measured in a throwaway environment with compose-plugins 0.2.0 from PyPI; the folder
names in the output below are shortened to `<throwaway venv>` and `<root-...>`, nothing else
is changed). Result, verbatim (`root-installed` is install, configure and enable with a
plug-in warning and a host warning acknowledged; `root-final` is the whole lifecycle):

```
######## root-installed
library used to READ: 0.2.0 <throwaway venv>/lib/python3.13/site-packages/compose_plugins/__init__.py
installs.jsonl: 3 lines; valid events 0; malformed 3
problems (line, reason): [(1, 'bad-keys'), (2, 'bad-keys'), (3, 'bad-keys')]
findings:
   malformed-line line 1 bad-keys | installs.jsonl line 1 is malformed (bad-keys) and is skipped
   malformed-line line 2 bad-keys | installs.jsonl line 2 is malformed (bad-keys) and is skipped
   malformed-line line 3 bad-keys | installs.jsonl line 3 is malformed (bad-keys) and is skipped
   snapshot-ahead line None None | installs.json record for hello_world is at event 3, beyond the last event 0 of installs.jsonl
last_seq: 0
state of hello_world: enabled | record keys: ['capabilities', 'consented_runs_as', 'domain', 'event_seq', 'granted', 'installed_at', 'manifest', 'manifest_sha256', 'path', 'runs_as', 'state', 'version', 'warning_digests']
manager.install_log_findings() count: 4
consent.jsonl read REFUSED: ConsentRefused - consent store <root-installed>/consent.jsonl line 1 is unreadable: consent record REFUSED: keys must be exactly ['domain', 'version', 'manifest_sha256', 'granted', 'decided_by', 'decided_at', 'host', 'decision'], plus op
a 0.2.0 state-changing call REFUSED: InstallLogRefused - install log REFUSED: an event could not be appended to <root-installed>/installs.jsonl (ConsentRefused); nothing changed
a new 0.2 event appended to a copy took seq 1; the file had 3 lines (seq 1..3)
######## root-final
library used to READ: 0.2.0 <throwaway venv>/lib/python3.13/site-packages/compose_plugins/__init__.py
installs.jsonl: 8 lines; valid events 0; malformed 8
problems (line, reason): [(1, 'bad-keys'), (2, 'bad-keys'), (3, 'bad-keys'), (4, 'bad-keys'), (5, 'bad-keys'), (6, 'bad-keys'), (7, 'bad-keys'), (8, 'bad-keys')]
findings:
   malformed-line line 1 bad-keys | installs.jsonl line 1 is malformed (bad-keys) and is skipped
   malformed-line line 2 bad-keys | installs.jsonl line 2 is malformed (bad-keys) and is skipped
   malformed-line line 3 bad-keys | installs.jsonl line 3 is malformed (bad-keys) and is skipped
   malformed-line line 4 bad-keys | installs.jsonl line 4 is malformed (bad-keys) and is skipped
   malformed-line line 5 bad-keys | installs.jsonl line 5 is malformed (bad-keys) and is skipped
   malformed-line line 6 bad-keys | installs.jsonl line 6 is malformed (bad-keys) and is skipped
   malformed-line line 7 bad-keys | installs.jsonl line 7 is malformed (bad-keys) and is skipped
   malformed-line line 8 bad-keys | installs.jsonl line 8 is malformed (bad-keys) and is skipped
   snapshot-ahead line None None | installs.json record for hello_world is at event 8, beyond the last event 0 of installs.jsonl
last_seq: 0
state of hello_world: uninstalled | record keys: ['domain', 'event_seq', 'last_version', 'state', 'uninstalled_at']
manager.install_log_findings() count: 9
consent.jsonl read REFUSED: ConsentRefused - consent store <root-final>/consent.jsonl line 1 is unreadable: consent record REFUSED: keys must be exactly ['domain', 'version', 'manifest_sha256', 'granted', 'decided_by', 'decided_at', 'host', 'decision'], plus option
a new 0.2 event appended to a copy took seq 1; the file had 8 lines (seq 1..8)
```

What it says, against `[CXC-PC-V03-LIFECYCLE-RECORD-COMPAT]` and `[CXC-PC-V03-STORES-COMPAT]`:

- Every 0.3 `installs.jsonl` line is reported by 0.2.0 as `malformed-line` with reason
  `bad-keys` and skipped (0 valid events in both roots), and nothing raises.
- 0.2.0 also reports a `snapshot-ahead` finding for each plug-in (spec 95 r27 lists it),
  because it skips every log line and so sees `installs.json` ahead of the log
  ("record is at event 3, beyond the last event 0").
- 0.2.0 refuses the consent line that carries `acknowledged_warnings` loudly
  (`keys must be exactly ...`), and because enable, disable, uninstall and a non-widening
  upgrade carry the last granted consent into their log entry, a 0.2.0 `disable` on that root
  raised `InstallLogRefused` (cause class `ConsentRefused`): nothing changed. A roll-back
  after warnings were acknowledged needs a person.
- A new 0.2 event appended after a roll-back took `seq` 1, repeating the `seq` of a skipped
  0.3 line.

Hosts move their pin forward; do not point 0.2.0 at a state root 0.3 has written to.

### Tests

New: `tests/test_v03_*.py`, one test or more per v0.3 test node of spec 95 and each negative
control, named with the node id. Tests of 0.2 whose assertion IS the library's own contract
constant, the footer, the key set of a library-written log line, or the old `accepted=False`
behaviour were adapted and are listed in the build report; the 0.2 fixtures are unmodified.

## 0.2.0

Implements the Shared Plug-in Contract v0.2 (ComposeIO spec 95 revision r24 plus its v0.2
delta, the `CXC-PC-V02-*` nodes; tag `plugin-contract-v0.2`). Contract 0.2 is an additive
MINOR over 0.1. `HOST_CONTRACT` is `"0.2"`: the library reads manifests that state 0.1 or
0.2 and refuses a newer MINOR naming both versions. A 0.1 host refuses a "0.2" manifest.
This entry was written after the release, from the tags `plugin-contract-v0.1` and
`plugin-contract-v0.2` and from spec 95; the release had no changelog of its own.

### Added

- **`license`** (optional manifest field): an SPDX expression, shape-checked, shown on the
  consent screen as declared and not verified. It is never part of a grant and never a
  reason to ask for consent again (`[CXC-PC-V02-LICENSE-FIELD]`).
- **`eula`** (optional manifest field): the path of one UTF-8 text file inside the package,
  read without running any plug-in code (`[CXC-PC-V02-EULA-FIELD]`). A declared EULA is
  part of the consent content: `ConsentContent.eula` carries its exact text and sha256, and
  `ConsentContent.text()` and the library's consent screen show the text unaltered before
  the accept and refuse controls (`[CXC-PC-V02-EULA-DISPLAY]`).
- **`license` and `eula` are valid only in a manifest that states `contract: "0.2"`**: a
  "0.1" manifest that carries either is refused at install, naming the key and "defined
  from contract 0.2" (`[CXC-PC-V02-VERSION-0-2]`).
- **Two schema files**, selected by the manifest's `contract`: `manifest-0.1.schema.json`,
  byte-identical to 0.1.0's, and `manifest-0.2.schema.json`
  (`[CXC-PC-V02-SCHEMA-FILES]`).
- **`consented_eula_sha256`**, a new optional keyword argument of `PluginManager.install`
  and `PluginManager.upgrade`. For a manifest that declares `eula` the caller passes the
  sha256 of the EULA the operator was shown; the library re-reads the file and raises
  `EulaShaMismatch` (naming `consented_eula_sha256`), before the gate and with nothing
  written, when the argument is missing, malformed, given for a manifest without `eula`,
  or different from the file's digest (`[CXC-PC-V02-EULA-HASH-RECORD]`).
- **Re-consent on a changed EULA**: an upgrade whose EULA digest differs from the one the
  installed version was consented to runs the gate even when no permission widens; a
  removed EULA does not. The gate runs once when both a widening and a changed EULA apply
  (`[CXC-PC-V02-EULA-RECONSENT]`).
- **`PluginManager.record_decline(prompt, *, decided_by)`**: appends exactly one `refused`
  consent record for a prompt this manager prepared (`prepare_install` or
  `prepare_upgrade`) and returns it. It writes nothing else, calls no gate and no host
  callback, and never contacts the plug-in. A prompt this manager did not prepare raises
  `PromptNotPrepared`; a prompt whose domain's install record changed since it was
  prepared, or that was already declined, raises `PromptStale`; each refusal writes nothing
  (`[CXC-PC-V02-RECORD-DECLINE]`, `[CXC-PC-V02-RECORD-DECLINE-PROMPT-VALIDITY]`,
  `[CXC-PC-V02-RECORD-DECLINE-SIDE-EFFECTS]`).
- **The install log, `installs.jsonl`**: an append-only event log beside `installs.json`
  (`InstallLog`, `PluginManager.install_log`). Every snapshot write (`install`, `upgrade`,
  `enable`, `disable`, `uninstall`) is preceded by one event, appended and synced before
  `installs.json` is rewritten; the record then carries `event_seq`, the `seq` of that
  event. A failure after the append leaves an `abort` event naming the exception class,
  never its message. Each event carries the manifest sha256 in force and the consent it
  happened under (`consent_basis`: `recorded`, `carried` or `none`). The file is created on
  the first transition and never back-filled; the library never rewrites, truncates or
  prunes it (`[CXC-PC-V02-INSTALL-LOG-FILE]`, `[CXC-PC-V02-INSTALL-LOG-EVENT]`,
  `[CXC-PC-V02-INSTALL-LOG-WRITE-ORDER]`, `[CXC-PC-V02-INSTALL-LOG-FAILURE-TEXT]`).
- **`PluginManager.install_log_findings()`**: a tuple of `InstallLogFinding(kind, domain,
  seq, line, code, message)`, read afresh on each call, never written, never raising, and
  never repairing or blocking anything. Kinds: `unreflected-event`, `snapshot-ahead`,
  `malformed-line`, `seq-gap`, `unreadable`. The web manager's index page lists the same
  messages under "Install log findings" (`[CXC-PC-V02-INSTALL-LOG-DIVERGENCE]`,
  `[CXC-PC-V02-INSTALL-LOG-MALFORMED-LINES]`, `[CXC-PC-V02-INSTALL-LOG-FINDINGS-METHOD]`).
- **The fixture `hello-world-eula`** (contract 0.2, declares a EULA) and the helper
  `eula_text_shown(rendered, prompt)` for a host's own consent-screen test.
- **Top-level exports**: 0.1.0 exported only `__version__`; 0.2.0 adds `EulaShaMismatch`,
  `InstallLog`, `InstallLogFinding`, `InstallLogRefused`, `PromptNotPrepared`,
  `PromptStale` and `eula_text_shown`.

### What a host moving from 0.1 must do

- **Show the EULA or refuse.** A host whose consent screen offers accept for a prompt whose
  `content.eula` is not None MUST show `content.eula.text` exactly and in full on that
  screen, before the accept control. A host that cannot show it MUST refuse to install that
  manifest and MUST NOT offer accept without it. A summary, a truncation or a newline
  normalisation does not count. Test your screen with `eula_text_shown` and the
  `hello-world-eula` fixture; a host with no screen asserts that installing the fixture is
  refused (`[CXC-PC-V02-EULA-HOST-OBLIGATION]`). A caller written for 0.1 that omits
  `consented_eula_sha256` is refused with `EulaShaMismatch` for a manifest that declares
  `eula`, and only for such a manifest.
- **Record a decline you handle yourself.** A host that shows its own consent screen and
  takes the operator's refusal without calling `install` or `upgrade` records it with
  `record_decline(prompt, decided_by=...)`. The refusal path of `install` and `upgrade`
  with a refusing decision is unchanged from 0.1.
- **Read the install log's findings.** `install_log_findings()` is for the host to act on
  (for example, to raise an alert); the library only reports.
- **Expect `enable`, `disable`, `uninstall` and a non-widening `upgrade` to read
  `consent.jsonl`.** The event of each carries the most recent granted consent record for
  the domain, so a consent store with an unreadable line makes those operations fail with
  `InstallLogRefused` (cause class `ConsentRefused`), nothing changed. In 0.1 they never
  read the consent store.
- **Uninstall from the web manager now takes two steps.** `POST .../uninstall` shows a
  confirm screen listing what will be removed, and only the confirm uninstalls; a confirm
  for a plug-in that changed after the screen was shown is refused
  (`[CXC-PC-V02-UNINSTALL-CONFIRM]`, `[CXC-PC-V02-UNINSTALL-CONFIRM-BINDING]`). This is the
  one change that is not additive, for a scripted client of that route.
- **No new `Host` member is required.** A `Host` written against 0.1 runs unchanged
  (`[CXC-PC-V02-STORES-COMPAT]`).

### State files

- **`consent.jsonl`**: a record has the eight 0.1 keys (`domain`, `version`,
  `manifest_sha256`, `granted`, `decided_by`, `decided_at`, `host`, `decision`) plus, only
  when the manifest declares `eula`, `eula_sha256` (64 lowercase hex, omitted rather than
  null, written on a `refused` record as well as a `granted` one). The hash is not a grant
  string. A record for a manifest without a EULA, including a `record_decline` record for
  one, has exactly the eight keys; a refusal record carries no `kind` key. The 0.2 reader
  accepts the eight keys plus `eula_sha256` and refuses any other key set, naming the key.
- **`installs.json`**: still `{domain: record}`. A record gains two optional keys,
  `event_seq` and `eula_sha256` (present while the installed manifest declares `eula`; an
  upgrade to a manifest without one removes it). A 0.1 file is read unchanged; a record
  without `event_seq` reads as event 0.
- **`installs.jsonl`**: new; absent under 0.1. A state root written only by 0.1 yields no
  install-log finding.

### A 0.1.0 library on a state root a newer library wrote

Read from the 0.1.0 code at `plugin-contract-v0.1`, and confirmed by running the released
0.1.0 on a state root that 0.5.1 wrote:

- **`consent.jsonl`**: 0.1.0 accepts a consent record only when its keys are exactly the
  eight above. Any other key raises `ConsentRefused` ("keys must be exactly ..."). The keys
  newer libraries add are `eula_sha256` (0.2.0, a plug-in that declares a EULA),
  `acknowledged_warnings` (0.3.0, a warning was acknowledged) and `ui_exposure` (0.5.0, a
  host that exposes plug-in UIs beyond loopback). The store is append-only, so from the
  first such line on, every 0.1.0 read of the consent store (its consent list and the web
  manager's consent-records page) raises. 0.1.0 appends a consent record without reading
  the file, and its `enable` and `disable` never read it.
- **`installs.json`**: 0.1.0 ignores record keys it does not know. Its `enable`, `disable`
  and `upgrade` rewrite the record and keep those keys, `event_seq` among them; its
  `install` and `uninstall` write a new record without them.
- **`installs.jsonl`**: 0.1.0 never opens or writes it, so a transition it makes leaves no
  event, and the record can then point at an event that no longer describes it.
- Hosts move their pin forward; restore a byte copy of the state root before running an
  older library on it.

### Tests and conformance

The compose_plugins suite at the `plugin-contract-v0.2` commit: 1359 passed, 0 skipped (as
recorded in spec 95). Conformance counts for 0.2.0: not recorded.

## 0.1.0

The first release: the shared plug-in contract library, implementing the Shared Plug-in
Contract v0.1 (ComposeIO spec 95 revision r24; tag `plugin-contract-v0.1`). Its only
runtime dependency is `composebus==0.1.2`. This entry was written after the release, from
that tag and its message; the release had no changelog of its own.

- `HOST_CONTRACT` is `"0.1"`: a manifest with the same MAJOR and a MINOR at or below the
  host's is accepted; a newer MINOR or another MAJOR is refused naming both versions.
- The manifest validator and the JSON Schema `manifest-0.1.schema.json`; the manifest
  reader, which runs no plug-in code, and the `manifest_sha256` rule (the exact bytes, no
  canonicalisation).
- Consent content rendered from the manifest alone, the granted set, the widening rule (an
  upgrade runs the consent gate when it widens), and the append-only consent store
  `consent.jsonl`. A consent record has exactly the keys `domain`, `version`,
  `manifest_sha256`, `granted`, `decided_by`, `decided_at`, `host` and `decision`.
- The `Host` protocol and `PluginManager` with `install`, `enable`, `disable`, `upgrade`
  and `uninstall`; install records in `installs.json` (`{domain: record}`), kept after
  uninstall as `state: "uninstalled"`; stored config validated before the plug-in is
  instantiated.
- `compose-plugin build` and the enable-time drift check; the in-process and subprocess
  runner; the plain web Plugin Manager; the conformance script with the hello-world v1 and
  v2 fixtures.
- The top-level `compose_plugins` package exports only `__version__`.
- Conformance at the tag: 19/19 in-process, 21/21 subprocess (hello-world fixture,
  ComposeIO target).
