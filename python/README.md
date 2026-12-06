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
| `plugins` | compose-plugins 0.6.0 | the ComposeServer plug-in host |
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

## What is not in this package

The agent-operations tools kept in the source repository (the decision-graph,
defect and session tooling) depend on tooling that is not published, so they
are not part of this distribution. The maker project files and the demo
programs also stay in the repository.

## Licence

MIT. See `LICENSE`. The vendored `mermaid.min.js` is MIT-licensed by its
authors; its notice ships beside it.
