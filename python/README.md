# composeio

ComposeIO is software-defined I/O for hardware projects. Every participant, a
display, a sensor, a microcontroller or a program, is a peer on a bus. Peers
publish and subscribe named values (namespaces) such as `throttle = 0.7`;
none of them holds a reference to another, and none of them knows which wire a
message rode on. Behaviour is set in configuration (YAML), not in firmware.

This package is the Python platform:

- **the bus**: namespaces, typed state engines, local and bridged scopes. The
  kernel is the `composebus` distribution; `composeio.bus` and the other kernel
  module names resolve to it.
- **the transports**: MQTT, UART, CAN, WebSocket, HTTP relay, MCP, replay and
  synthetic sources, behind one connector contract.
- **apps**: `ComposeApp`, which gives every app an in-process bus and an
  external bus bridged over a transport, and the bus-native storage clients
  (`bus://` assets and `doc://` documents).
- **the plug-in host** for ComposeServer, on the shared `compose-plugins`
  contract library.
- **the render engine** (ComposeUX): widgets defined once against a small
  canvas contract and drawn with Skia, plus `.compose.yaml` surfaces.

Source, firmware and specifications: <https://github.com/740Dave/composeio>.

## Install

```
pip install composeio
```

The core needs only `composebus`, `pyyaml` and `pydantic`. Everything with a
heavier dependency is an extra:

| extra | adds | for |
|---|---|---|
| `mqtt` | paho-mqtt (1.6.1 or 2.x) | the MQTT transport, the usual external bus |
| `render` | numpy, skia-python, freetype-py, PySDL2 | the render engine, widgets, Composer and live windows |
| `plugins` | compose-plugins 0.6.1 | the ComposeServer plug-in host |
| `uart` | pyserial | the serial transport |
| `terminal` | pyte | the terminal surfaces |
| `ws` | websockets | the WebSocket listen connector |
| `mcp` | mcp, starlette, uvicorn | serving the MCP connector |
| `audio`, `nfc`, `media` | miniaudio, smbus2, av | the audio, NFC and media peripherals |
| `all` | every extra above | everything except the test tools |
| `dev` | pytest, pytest-cov | running the test suite |

For a bus app that talks MQTT:

```
pip install 'composeio[mqtt]'
```

To render surfaces as well:

```
pip install 'composeio[mqtt,render]'
```

A module that needs an extra you did not install fails at import (or at first
use) with an error naming what is missing.

### Modules that need more than the extras you install

Checked by importing every shipped module, one per fresh interpreter, from a
clean install:

| module | needs |
|---|---|
| `composeio.render.skia_backend`, `composeio.render.window`, `composeio.render.ft_text` | the `render` extra |
| `composeio.composer.__main__` | the `render` extra; it is the `python -m composeio.composer` entry point, so importing it starts the Composer window |
| `composeio.render.examples.fingerprint.binder`, `.drive`, `.drive_enroll_station`, `.drive_monitor`, `.enroll_station` | the `fingerprint_service` package from the source repository (`services/` on `PYTHONPATH`); these are example drivers for that service |
| `composeio.composeserver_plugins` (building the host) | the `plugins` extra |
| `composeio.plugins.fingerprint_manager` (running the plugin) | the `fingerprint_service` package, as above |

## A first bus

```python
from composeio.bus import ComposeIOBus

bus = ComposeIOBus()
bus.ensure_namespace("demo/throttle", "json")
bus.subscribe("demo/throttle", lambda ns, new, old: print(ns, old, "->", new))
bus.publish_state("demo/throttle", 0.7)
print(bus.get_state("demo/throttle"))
```

## What listens on the network, and who can reach it

A few parts open a network port: the HTTP faces of the `bus_storage` and `fingerprint_template_store`
plug-ins, the `WebBusModule` page, the WebSocket and MCP endpoints of a `ComposeServer`, and the port of a `PeerHub`
(`composebus.peer`, in the composebus package).
**They have no login.** The one exception is a `PeerHub` that you give an `auth_token`: it lets in
only the machines that send it.

So each one listens on **this computer only** (`127.0.0.1`) until you give it another address. A blank
host, or `None`, counts as not given, except at the MCP endpoint, which refuses a blank host and `None` and does not
start. Until then, a connection from another machine is refused
("connection refused").

To let other machines in, set the host: `http_host` in the plug-in's config, `WebBusModule(host=...)`,
`attach_ws_endpoint(host=...)`, `attach_mcp_endpoint(host=...)`, `PeerHub(host=...)`. The address of one
network interface opens it to that network; `0.0.0.0` opens it to every network the computer is on. The
MCP endpoint refuses `0.0.0.0`, and it refuses a blank host, so give it the address of one interface.
Anyone who can reach that address and port can then read and change what the part holds, so do this only
on a network you trust.

An opened part writes one WARNING line with its name, the address, the port and, when it asks for no
token, the words "no login". A part on this computer only writes one INFO line instead: "listens on
127.0.0.1:PORT (this machine only); set <setting> to change that". Python shows INFO lines only when the
program has logging set up, for example with `logging.basicConfig(level=logging.INFO)`.

**In a container**, a part that listens on `127.0.0.1` can't be reached through a published port: the
connection is refused, or it is closed without an answer. If you publish the port of one of these parts, set its
host inside the container, and publish the port to this computer only where you can. For the
`fingerprint_template_store` plug-in on port 8422 that is `-p 127.0.0.1:8422:8422` and, in the tenant
manifest:

```json
{"plugins": [{"plugin": "composeio.plugins.fingerprint_template_store:FingerprintTemplateStorePlugin",
              "config": {"http_host": "0.0.0.0", "http_port": 8422}}]}
```

For a `WebBusModule` it is `WebBusModule(host="0.0.0.0")`; its port is 8889 unless you set another.

A ComposeServer in a container, with its broker, health check, log limit and backups, is described in
`services/composeserver/README.md` in the source repository.

Versions 0.1.0 to 0.1.3 listened on every address by default (`WebBusModule` and the HTTP faces of
the two plug-ins). If you relied on that, set the host yourself when you upgrade (see the changelog).

## What is not in this package

The agent-operations tools kept in the source repository (the decision-graph,
defect and session tooling) depend on tooling that is not published, so they
are not part of this distribution. The maker project files and the demo
programs also stay in the repository.

## Licence

MIT. See `LICENSE`. The vendored `mermaid.min.js` is MIT-licensed by its
authors; its notice ships beside it.
