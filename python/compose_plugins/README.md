# compose-plugins

The shared plug-in contract library for ComposeIO's ComposeServer and for
Gnomon, implementing the Shared Plug-in Contract v0.7 (ComposeIO spec 95,
`[SPEC:CXC-PLUGIN-CONTRACT]`, revision r24 plus its v0.2 delta plus the v0.3, v0.4 and v0.5 deltas,
sections 18, 20 and 21, the notices of contract 0.6, and `[SPEC:REQREP-REQUEST-REPLY]` for contract 0.7). It is the layer a plug-in is INSTALLED and
CONSENTED to, plus the shared manager that drives it. See `CHANGELOG.md` for what each release changes
and what was measured.

Contract 0.7 adds request and reply on the bus, layer 1, the in-host core. A question that only one owner can
answer is a request: an ordinary bus message on `verbs/<verb>/request` that ends in one outcome on the asker's
reply namespace `replies/<kind>/<id>`, either the owner's answer or a refusal, `timeout(taken)` or `failed(taken)`
written by the host. A plug-in asks, answers or watches a verb only with the operator's consent, through the
manifest key `verbs` (`answers`, `asks`, `watches`). It needs `composebus==0.1.8`. Requests between processes on
one bus and bridges are not in this release. A manifest of an earlier contract is read as before.

Contract 0.6 adds notices on the bus, a tab for a plug-in's page and its page at home (see "For
plug-in authors" below), and a host that never waits for a plug-in in its own process. Plug-ins of
contract 0.1 to 0.5 run on as they are.

Contract 0.5 is an additive MINOR over 0.4 that adds one optional manifest field, `ui` (an
object with `port_arg`, `ui_path` and optional `health_path`; valid only in a manifest that
states 0.5): the plug-in declares once, for every host, how its UI is reached. The library
records and shows it and never starts or checks the UI; the installing host's own section may
repeat a value only if it is the same; changing it in an upgrade asks for no consent.

Contract 0.4 is an additive MINOR over 0.3 that adds one optional manifest field,
`may_not_embed` (a boolean, default false; valid only in a manifest that states 0.4): when
true, a host that embeds plug-in apps opens that plug-in's app only in a separate window. The
library records and shows it and never verifies it; changing it in an upgrade asks for no
consent.

Contract 0.3 is an additive MINOR over 0.2 that FREEZES the manifest schema: optional
`capabilities` (`agent-messaging` is defined) and `warnings` (`{id, title, text}`, each
acknowledged on its own, its sha256 stored in the consent record); an optional
`Host.policy` hook (host-required warnings, refusal by policy) and `Host.data_dir`;
consent only at install and at an upgrade that widens or changes the EULA, a capability
or a warning; a refuse that always stops (an upgrade with no gate and `accepted=False`
raises `OperatorDeclined`); an operator-attributed lifecycle record in `installs.jsonl`
(`operator`, `result`, `consent_id`, new events `configure` and `decline`); an advisory
for grant-bearing `config_schema` fields; and a keep-or-delete choice for the plug-in's
data folder at uninstall. A host that mounts the web manager MUST keep every
state-changing route out of agents' reach (`[CXC-PC-V03-HOST-AGENT-BLOCK]`): the
library cannot tell a person from an agent.

Contract 0.2 is an additive MINOR over 0.1: optional manifest fields `license`
(an SPDX expression, informational) and `eula` (a package-relative UTF-8 text
file, shown verbatim at consent, its sha256 stored in the consent record);
`PluginManager.record_decline(prompt, *, decided_by)`; the append-only install
event log `installs.jsonl` and `PluginManager.install_log_findings()`; and a
confirm step in front of uninstall in the web manager. The one non-additive
change: the web manager's `POST .../uninstall` no longer uninstalls, it shows
the confirm screen.

One runtime dependency: `composebus==0.1.8` (the runtime `ComposePlugin` and
its `MessageType` names). No ComposeIO distribution is required, so a host
that is not ComposeIO can use the library on its own.

## What is in the package

| module | what |
|---|---|
| `compose_plugins.manifest` | the v0.1 manifest validator (authoritative) and the shipped JSON Schemas, one per contract (`schema/manifest-0.1.schema.json` and `schema/manifest-0.2.schema.json`, both byte-identical to the compose-plugins 0.2.0 files, `schema/manifest-0.3.schema.json`, byte-identical to the compose-plugins 0.3.0 file, and `schema/manifest-0.4.schema.json`, byte-identical to the compose-plugins 0.4.0 file, and `schema/manifest-0.5.schema.json`, frozen at the tag; `schema_for(manifest)` picks by the manifest's `contract`), generated from the validator's own patterns |
| `compose_plugins.package` | reading `manifest.json` from a directory or a wheel WITHOUT executing anything, and the `manifest_sha256` rule (exact bytes, no canonicalization) |
| `compose_plugins.version` | the contract version rule: a host accepts the same MAJOR and a MINOR at or below its own, and refuses anything newer, naming both versions |
| `compose_plugins.consent` | consent content rendered from the manifest alone, the granted set, the widening rule, and the append-only consent-record store |
| `compose_plugins.host` | the `Host` protocol each host implements: consent gate, install root, own host-section validator and renderer, auth hook, `extra_panels`, supported isolation levels |
| `compose_plugins.lifecycle` | `PluginManager`: install, configure, enable, disable, upgrade and uninstall, with the state machine of the contract |
| `compose_plugins.config` | config validated against `config_schema` before the plug-in is instantiated; invalid config parks loudly |
| `compose_plugins.derive` | `compose-plugin build` (writes `config_schema` and `bus` into `manifest.json` from the class) and the enable-time class/manifest drift check |
| `compose_plugins.runner` | running a plug-in in-process, or in a child process over an inherited `AF_UNIX` socketpair (never a network listener); a queue and a writer thread for each child, so the host never waits |
| `compose_plugins.peers` | (0.6) notices on the bus: the base classes `Emitter`, `Collector` and `Watchdog`, the data classes of a notice, `format_line`, and the stores `MemoryStore` and `FileStore` |
| `compose_plugins.store` | the install records (the registry), stored config, and the append-only install event log `InstallLog` with its findings |
| `compose_plugins.web` | the plain Plugin Manager: server-rendered HTML, a mountable WSGI app that is correct under any URL prefix, with the host's auth hook and CSRF defence |
| `compose_plugins.plugin_list` | the plug-in list: reading the lists of the sources a host names, marking each entry, and downloading one artifact into the consent screen (below) |
| `compose_plugins.conformance` | the conformance script (below) |
| `compose_plugins.fixtures` | the hello-world v1 and v2 conformance plug-ins, and `hello-world-eula` (contract 0.2, declares a EULA); unmodified since 0.2 |

```python
from compose_plugins.package import read_manifest
from compose_plugins.manifest import validate_manifest

mf = read_manifest("path/to/plugin_dir_or.whl")      # executes nothing
m = validate_manifest(mf.data, host="myhost",
                      section_validator=my_section_validator, package=mf.package)
```

## For plug-in authors

Contract 0.6 adds three optional keys to `manifest.json`. A manifest that states contract 0.5 or
older and has one of them is refused, naming the key and 0.6.

- **`notices`**: the notices a plug-in in its own process may send and read,
  `{"publishes": ["mail"], "subscribes": ["notice/operator/*"]}`. A notice is a STATE message named
  `notice/<audience>/<kind>`, and `operator` is the person. `publishes` lists kinds; `subscribes`
  lists `notice/*`, `notice/*/<kind>`, `notice/<audience>/*` or `notice/<audience>/<kind>`, at most
  16 of each. Each entry has its own line in the consent, and the host passes nothing else. One
  plug-in reaches at most 64 audiences with one kind in a run; the host refuses and counts the rest.
- **`tab`**, beside `ui`: `{"after": "decisions", "badge": "mail"}` asks for a tab below one of the
  host's pages, with the number of your notices of that kind. `{}` asks for a tab at the host's usual
  place.
- **`home_network`**, in `ui`: the reason why your page should open from other devices in the home
  network. If the operator agrees and the host offers it, the plug-in has `ui_home` before `start`:
  `{"host": "<IPv4 address>", "token": "<text>"}`, else None. A plug-in without `home_network` gets
  no `ui_home`.

Before `start` every plug-in also has `data_dir`: the full path of the folder that is its own. It
stays the same after an update; the library doesn't make the folder. A plug-in that has a value of
its own under that name keeps it.

The package `compose_plugins.peers` has three base classes for notices. An `Emitter` repeats what
is pending, whole, every `period_s`, so nothing is lost when a listener starts late. A `Collector`
hears the names in its `accepts` and passes each item on once: an urgent one at once, others at
their age, as one short line. It keeps the items of a source that went offline and marks them "as
of". A `Watchdog` is a Collector that reports an emitter of its `expects` that went offline, once
for each outage. This example is the one in `help(compose_plugins.peers)`:

```python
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
```

What a sender gives is held within limits, and each limit is counted in `counts()` when it is hit. A
Collector clamps a sender's numbers on the way in and counts such a frame as `clamped`: `period_s`
into 0.5 s to 3,600 s, `validity_s` and an item's `after_s` to at most 30 days (`validity_s` stays
at least three of the clamped periods), `total` to at most 1,000,000. Only the clamped numbers are
used. It holds at most `names_limit` names (1,000) and `emitters_limit` emitters (1,000; the
emitters in `expects` that have spoken are counted too). A frame under a new name above the limit, if nothing else refuses it,
takes the place of the silent name (no frame for three of its periods) that has been quiet longest,
which is forgotten with its items and counted as `names-dropped`. If no name is silent, the frame is
refused as `too-many-names`. A frame of a new emitter above its limit takes the place of the emitter
that has been silent longest, if that one has been silent past its forgetting time (three of its
clamped periods and 300 s, 3 hours and 5 minutes at most); it is forgotten with its items and counted
as `emitters-evicted`. If none is that silent, the frame is refused as `too-many-emitters`. An
emitter in `expects` is never forgotten for another. The emitter is the sender's own word (see below),
so a sender that keeps 1,000 emitter names alive, each renewed once in about three of its periods,
keeps a new honest emitter out (`too-many-emitters`) for as long as it does so; the ones in `expects`
are not counted against that. A name without items that has had no frame for a day is forgotten, and so is an
emitter not in `expects` that holds no item once its last frame is three of its periods and 300 s
old (3 hours and 5 minutes at most; a Collector that was away first waits one more of its periods),
with its condition. Between two steps at most four frames of one name wait, the last heard, and four
times `names_limit` in all; above that the oldest heard goes, counted as `inbox-dropped`. An
audience with eight open tickets gets no new digest until one is answered or `ticket_s` has passed,
and a step offers at most 32 digests: the next step goes on with the audiences after the last one
served. There are at most 200 marks for a name and 20,000 in all; above that the oldest go, counted
as `marks-dropped`: of a name the mark touched least lately, and for all, those of the name touched
least lately. Its item may be told again. `confirmed` saves the marks before it returns, so a step with 32 answers
saves up to 32 times; with 20,000 marks of ids of 128 characters (allowed) each save replaces and syncs
a file of 2.7 MB: about 88 MB and 0.5 s a step on the disk of the review. A mark of an item that its name no longer sends goes once
the item has been out of the frames for more than a day. A frame larger than 256 KiB, or whose
`as_of` or `since` lies before 2000 or after 2200, is refused as `bad-frame`, and so is a frame with a
text over its limit, in characters: `instance` 33, `emitter` 32, `kind` 32, `audience` 64, the name 104,
`fragment` 40, an item's `id` 128 and `text` 60, `as_of` and `since` 24. The limits are checked before
anything else is read, and a refused frame is counted at once and nothing of it is kept or used as a
key, so what waits for a step is at most four frames a name, each of the size of a right frame. An Emitter whose wall
clock is outside 2000 to 2200 sends nothing, logs that at most once a minute and counts it in
`counts()` as `clock-out-of-range`. A step costs time in proportion to what is held. The test
`test_bounds_fuzz.py` drives 1 to 64 random senders that break these rules, with every text at its limit
and over it, and emitters that hold an item and fall silent while new ones ask, through a Collector and
through the host, and checks each limit and the time of a step after every step, and the memory
after the sends and after each step; in the tests with the largest fields it measures the peak of each
hear and step. `test_bounds_faults.py` takes each cap and clamp out, one at a time, and wants the
instrument red. It measures what it names; it does not show that nothing else grows. A host keeps the
last value of each name that a plug-in's notices reach on its bus for as long as the host runs (up to
64 audiences of each kind a run, set by the host's bus, not by this package).

**What a child may make the host hold is counted in decoded weight, not in bytes.** A line is
counted in bytes, memory is paid in objects: a notice of 256 KiB that is a list of `{}` is held as
6 MiB, and the host's bus keeps 1,000 messages. So every message of a plug-in's process that the
host would keep or publish may weigh at most 64 KiB decoded (`compose_plugins.weight`: a list 104
bytes, a dict 104 and 64 more if it is not empty, a place of a dict 72, a number 48, an ASCII text 80
and a byte for each character, any other text 104 and 4 bytes for each character). These are the
WORST that Python 3.10 to 3.14 takes, so the weight is an upper bound of what the parse holds: held
over weight is at most 1.0 for every shape of the tests, measured with `tracemalloc` and with the
allocator's own sizes (a right frame is under 300 nodes and weighs about 31 kB with 20 items and
every text at its limit). It is checked before anything is kept or published: on the raw line, by a
count of `[`, `{`, `,` and `:` at C speed, so that a line of 16 MiB of `[]` costs a count and not a
parse (the 16 MiB limit of a line is the contract's and stays); on the raw line again, by a scan for
a run of more than 32 digits, which is refused as well (an integer of thousands of digits takes
Python a quarter of a second to parse, with the GIL held; ints of 64 bits have 20 digits, a float
17); and exactly on what the parse made. The scan reads the raw line before it is parsed, so it
applies everywhere in a message, inside a text too: a notice or an event whose text holds 33 or more
digits in a row is refused and counted (`publishes_refused` and `heavy["prescan"]`), and the plug-in runs
on. If a text must carry a long number, write it as something other than one unbroken run of digits, for
example in groups (`1234 5678 ...`). Each
refusal counts in `publishes_refused`, in the plug-in's `heavy` (`prescan` and `exact`) and in one
log line a minute, and the plug-in runs on. The log of the host bus (1,000 messages) holds at most
1,000 x 64 KiB = 62.5 MiB of decoded objects (about 66 MiB with the 4 KiB around each message),
and each name keeps at most 64 KiB, on every supported Python, by construction (the most that a
message of any shape of the tests held in the instrument was 0.99 of its 64 KiB). While it is read, one line of 16 MiB takes up to about 37 MiB of the host's memory at its peak, for each plug-in that reads one at the time. This is for every message
of a child, an event too: a message of a plug-in over 64 KiB decoded, such as a picture sent as one
text, is refused; send it by another way (a file whose name is the message). The text of the reason
of a `degraded` control frame is the one text that is cut and kept, to 1,000 characters.

**The `emitter` of a frame is the sender's own word.** Nothing proves it: any code that may send a
notice can write another's emitter name into its frame. So a Collector can't tell two senders that
use one name apart, and a `Watchdog` of the host's own emitters can be fooled by a plug-in that is
allowed notices of any kind: a `stopping` frame under the name `disk` opens an outage that isn't
there, and `ok` frames under it hide one that is. Let a Watchdog expect only emitters whose senders
you trust. A frame of another emitter's name with a short `period_s` replaces what a Collector holds of that
emitter, and at the limit a new emitter can then evict the honest one that it was taken for; its next frame
brings the state back, one period later, but the items of a source that is offline do not return. Likewise,
at the limit a source that has been offline more than three of its periods and 300 s loses the items that
a Collector keeps for it to any new emitter, counted as `emitters-evicted`: the line that a Collector keeps
the items of a source that went offline holds below the limit, and at it for the time of the forgetting.

## Before you go back to 0.5

Once the operator has agreed to a plug-in with `notices`, `tab` or `ui.home_network`, a 0.5 library
can't read `consent.jsonl` any more, also after that plug-in is uninstalled. `resume` still works
there, but `configure`, `enable`, `disable`, uninstalling and an update without a question are
refused for every plug-in. Keep a copy of the state folder from before the first such install.

## Starting enabled plug-ins after a restart

A plug-in the operator enabled is still `enabled` after the host restarts, but nothing runs
until the host starts it. `PluginManager.resume(domain)` does that for one domain, so the host
decides the order, the pace and what one failure means; resume in-process plug-ins one
after the other, as two at once can disturb each other's imports, as with `enable`. It asks
no consent and writes nothing to the library's own stores. A start that fails for the plug-in's
reasons does not raise: the status reads `failed(<reason>)` and the host may call again; the
library never retries. Do not call `resume` from inside your own `publish_status`: it can start a
second copy that `disable` does not reach. Retry after the call that reported the status has
returned. If the
old host was killed, its runner ends by itself when the link closes: 0.02 s measured for an
idle plug-in, but not before a non-daemon thread of the plug-in, or a `start` still running,
returns. A `ui` plug-in's `resume` meanwhile answers `failed(... Address already in use ...)`
for the same port. Without a `ui` nothing refuses the new copy, so both run until the old one
ends; a host can wait a moment before its first `resume` after a crash. The library never
picks another port.

```python
for domain in pm.installs.domains():
    if pm.state(domain) == "enabled":
        status = pm.resume(domain)
        if status.startswith(("failed(", "parked(")):
            log.warning("%s: %s", domain, status)    # your call: retry later, alert, skip
```

## The plug-in list (for hosts)

A host can show lists of plug-ins in the Plugin Manager and offer each one through the
consent screen. The list section exists only when the host passes sources; with neither `list_sources` nor
`style_url` passed, every page is what it was. The library has no list source of its own: no constant, setting or
environment variable names one.

```python
from compose_plugins.plugin_list import ListSource
from compose_plugins.web import make_app

def sources():          # called on every request: a change of the settings needs no restart
    return tuple(ListSource(s["name"], s["address"]) for s in settings["plugin_lists"])

app = make_app(manager, list_sources=sources, style_url="/static/plugin-manager.css")
```

- `list_sources` is a tuple of `ListSource(name, address)`, or a callable of no arguments that
  returns one. A name is 1 to 40 characters on one line and unique; an address is `https://`
  with a host. Build them only from the operator's own settings, never from a request. An
  invalid tuple refuses `make_app`; an invalid set from the callable shows the installed
  plug-ins and one line, `The list "sources" could not be read: bad-sources: ...`.
- The file of a source is `{"list_version": 1, "plugins": [entry, ...]}`. An entry has exactly
  `domain`, `name`, `description`, `repository` (`owner/name`), `version`, `artifact_url`,
  `sha256`, `contract`, `hosts`, `requirements`, and may have `requires_python` (`>=3.10`)
  and `platforms` (`linux`, `macos`, `windows`). `artifact_url` must be
  `https://github.com/<repository>/releases/download/<tag>/<file>` of the entry's own
  repository, for every source. The numbers of `contract` and `requires_python` have at most
  9 digits, and a text holds no character that cannot be written as UTF-8 (a lone
  surrogate). Anything else makes the entry `invalid`, with its reasons; the other entries
  and the page are shown as usual.
- An entry is `runnable`, `blocked` (contract, Python, platform, host, requirements) or
  `invalid`, and is always shown, with its source's name and the reason in words.
- `review install` (or `review upgrade`, for a domain installed at another version) posts
  only the source and the domain. The library downloads the address of that cached entry,
  checks the sha256 before the file is opened, compares the wheel's `domain`, `version` and
  `contract` with the entry, and answers with the existing consent screen. Nothing installs
  without the operator's accept. The staged wheel is `<state_root>/downloads/<sha256>.whl`,
  deleted after the install or update or on a refusal; a leftover is removed by the next
  fetch once it is a day old. Leave `downloads/` alone when you clean the state root.
- Requests go only over https with verified certificates, at most 5 redirects, within 10 s
  for a list (1 MiB, 500 entries) and 60 s for an artifact (64 MiB). Each limit is one
  deadline for the whole request, redirects included, so a server that sends slowly is cut
  off too. Name resolution is outside that deadline: the system resolver bounds it, the
  library does not, so a slow resolver can hold a request past its limit. No token, cookie or `Authorization` header is ever sent, and no netrc is read.
  A list is cached for 5 minutes, a failure for 30 s; `POST <prefix>/list/reload` forgets them.
- **Proxies are ignored.** No proxy setting or variable (`HTTPS_PROXY`, `ALL_PROXY` and the
  rest) is read, so a host that can reach GitHub only through a proxy cannot read lists.
- **`SSL_CERT_FILE` and `SSL_CERT_DIR` change what is trusted.** The default transport uses
  Python's default certificate context, which honours both variables: whoever sets them for
  this process can name another trust store. Nothing turns verification off. (Whoever controls
  this process's environment already controls its import path, so refusing them would protect
  nothing more.)
- `PluginManager.available(sources)`, `read_list(source)` with `PluginManager.mark(parsed)`,
  and `PluginManager.fetch(entry)` are the same steps without the pages. `make_app` also takes
  `list_transport` and `list_environment`; the default transport is `https_transport()`.

The structure is plain and stays the same within a contract; the colours are the host's.
The library's own style sets `--pm-bg`, `--pm-fg`, `--pm-muted`, `--pm-border`,
`--pm-accent`, `--pm-warn` and `--pm-font` (light, and dark under `prefers-color-scheme`),
and the sheet at `style_url` (a path starting with `/`, or an `https://` address without a user
part) is linked
after it and may set any of them on `:root` or `.pm`. The class names:

| class | what |
|---|---|
| `pm` | the page's `body`, with the list opted in |
| `pm-installed` | the installed plug-ins |
| `pm-available` | the list section |
| `pm-source`, `pm-source-name` | one source, and its name |
| `pm-list-missing` | the one line of a source that could not be read |
| `pm-entry` with `pm-entry-runnable`, `pm-entry-blocked`, `pm-entry-invalid`, `pm-entry-installed` | one entry, and its state |
| `pm-name`, `pm-source-label`, `pm-state`, `pm-description` | the parts of an entry |
| `pm-fields`, `pm-field-<field>` | its fields (`pm-field-requires-python` and so on) |
| `pm-reasons`, `pm-reason`, `pm-reason-<code>` | its reasons |
| `pm-fetch` | the form of its button |

The codes, in a reason (`pm-reason-<code>`) or in a refusal (`<code>: <what is at fault>`):

| where | codes |
|---|---|
| `Reason` of an invalid entry | `missing-field`, `bad-field`, `unknown-field`, `duplicate` |
| `Reason` of a blocked entry | `contract`, `python`, `platform`, `host`, `requirements`; `bad-field` for a hand-made `Entry` whose `hosts` or `platforms` is not a tuple or list |
| `TransportError` | `unreachable`, `timeout`, `http-status`, `not-https`, `redirect-limit`, `too-large` |
| `ListUnreadable` | a `TransportError` code, `not-json`, `bad-shape`, `list-version` |
| `FetchRefused` | `not-runnable`, `artifact-host`, `sha-mismatch`, `manifest-mismatch`, `not-a-wheel`, or a `TransportError` code |
| `SourcesRefused` | `bad-sources` |

An `unreachable` that came from an exception says which one, in `cause` on `TransportError`,
`ListUnreadable` and `FetchRefused`; `str()` is then `<code>: <cause> (<what is at fault>)`, and the
logger `compose_plugins.plugin_list` writes a warning with the host's name and the cause. The default
transport gives the class name of the standard library's exception with these fields only: `errno`
and `strerror` of an `OSError` or a `socket.gaierror`; `library`, `reason` and `verify_message` of an
`ssl.SSLError` (for example `SSLCertVerificationError: [SSL: CERTIFICATE_VERIFY_FAILED] Hostname
mismatch ...`). The page's line shows the code, the cause (cut to fit) and the host, which is never
cut; the log keeps the cause, cut at 200 characters.

No credential or signed query is ever shown or logged by a refusal, because no text of a refusal
(`str()`, `repr()`, `args`, `part`, `cause`, `reasons`, the page's line, the 409 page, the log) quotes
free text. It is built only from:

- the code, the library's own words and the numbers it measured;
- addresses as `plugin_list.safe_url` renders them;
- the class name of an underlying exception, the standard library's fields above and the HTTP status
  code (never the reason phrase);
- the source's configured name, on the page's line and in a `list/fetch` refusal;
- of a list, an entry or a wheel's manifest, only a value that has the form of its field (an unknown
  key of a list is named only when it is a plain word).

A custom transport's own message is not shown, only its class name, because the library cannot tell
what a text it did not build holds; a `TransportError` it raises keeps its code, and its `part`
becomes the address that was asked for. A refusal is raised `from None`, so a logged traceback holds
no original exception. A list's own texts (names, descriptions, requirements) are shown on the page as
its content.
A reason of an invalid entry names the field at fault, and quotes a duplicated domain or an unknown
key only when it is a plain word; otherwise it says that it is withheld.

`safe_url` keeps the scheme, host, port and path of an address and replaces its user part, query and
fragment by markers (`<user removed>`, `?<query removed>`, `#<fragment removed>`). It replaces the
whole address (`<address removed>`) when it does not render cleanly: it is neither
`scheme://host[:port][path]` nor a path that starts with one `/`; it holds a space or another
character RFC 3986 forbids (non-ASCII included); its host is longer than 253 characters; its host and
port cannot be told from a user part; or its path holds another URL with a user part. One limit:
`https://u:12/abc@host/x` is, by the rules of URLs, the host `u`, port 12 and a path, and is shown
as one.

The one thing shown as given is the host's `style_url`, linked on the page, query included, because
it is the operator's own stylesheet link and the page must use it (one with a user part is refused).

## The conformance script

The contract is authoritative, and the conformance script is the arbiter
between hosts: a host that fails any step or negative control is
non-conformant. It runs the hello-world lifecycle in nine steps (install with
consent, configure, start, health, a publish/subscribe round trip, an upgrade
to v2 with re-consent and config migration, disable, re-enable, and uninstall
with the retained topic tombstoned and the consent record kept). It then runs
negative controls NC1 to NC10 (NC9: a non-widening upgrade with `accepted=False`
stops and writes one `decline` entry; NC10: a grant-bearing config property draws a
named advisory and is not refused), each of which must fail loudly. This happens once
per host and per isolation level the host supports. At the subprocess level it
also checks that the child holds no network socket and that a child crash is
reported as `failed(<reason>)`.

    python -m compose_plugins.conformance --target <module>:<factory> --isolation inprocess|subprocess

The factory is called as `factory(isolation, workdir)` and returns a TARGET
with `.manager`, `.bus`, `.host`, `.isolation`, `.operator` and `.close()`,
plus the two members added in spec 95 r24:

- `foreign_host: str` (REQUIRED): the name of another host. NC4's paired
  positive control puts an unknown key inside `hosts.<foreign_host>` and
  expects this host to ignore it and install the plug-in. The key is never put
  in this host's own section, so the control runs unchanged on every host. The
  runner refuses to run before step 1 if `foreign_host` is absent
  ("foreign_host missing"), equals `target.host.name`, or breaks the host-name
  rule; the refusal names the value, the exit status is 2, and nothing is
  installed.
- `host_section(fixture: str) -> dict` (optional): this host's own valid
  section for a fixture id: `hello-world-v1`, `hello-world-v2`, or a
  negative-control id `NC1` to `NC10`. Before every install it hands to the
  host, the runner writes that value at `hosts.<target.host.name>`, so the
  consented `manifest_sha256` covers it. A target without the hook gets `{}`
  there. The shared fixtures never decide a host's section: each host owns its
  own.

The script prints the observed value for every step, and exits 0 only when
every step and control passes.

## Tests

From a checkout of the ComposeIO repository:

    pip install ./python/composebus ./python/compose_plugins -r python/compose_plugins/tests/requirements.txt
    pytest python/compose_plugins/tests
