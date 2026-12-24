# Composer MCP server

Lets an agent (Claude Code or any MCP-capable client) drive the **Composer app** -- the ComposeUX visual design application -- through the same bus controls a human uses. The agent never touches MQTT directly; this server is the bridge.

It is specific to Composer. It is not a generic "agent on the bus" interface.

This server was renamed; see `python/CHANGELOG.md` (Unreleased) for the old names. Update any MCP client config that points at them.

**Spec**: `spec/09-composeio-intelligence-mcp-server.smd`

## Setup

### 1. Install composeio library

```bash
pip install -e /path/to/composeio/python/composebus -e /path/to/composeio/python
```

`composeio` depends on the ComposeBus kernel distribution `composebus==0.1.2`, which
lives beside it at `python/composebus`; the one command installs both.
Non-editable equivalent:

```bash
pip install /path/to/composeio/python/composebus /path/to/composeio/python
```

### 2. Install dependencies

```bash
pip install -r requirements.txt
```

### 3. Run

```bash
# Default: 127.0.0.1:8430 (this machine only), MQTT on localhost:1883
python -m composer_mcp

# With custom config. --host 0.0.0.0 opens it to the network: it has no login
python -m composer_mcp --host 0.0.0.0 --port 8430 --mqtt-broker 198.51.100.17

# Or via environment variables
MQTT_BROKER=198.51.100.17 MCP_PORT=8430 BUS_ID=composeio-dev python -m composer_mcp
```

### Bus identity (one instance per bus)

More than one ComposeBus may exist. Each server instance serves exactly ONE bus, named by `BUS_ID` (or `--bus-id`; default `composeio-dev`).

- The MQTT client id is `composer-mcp-<BUS_ID>-<short host>-<pid>`, so two instances never share a client id (a broker drops the older of two clients that share one).
- The bus id is in the server's `instructions` at initialize, in every tool description, and in `/health` (fallback mode), so an agent connected to several instances can tell them apart.
- The bus namespaces themselves (`composer/intelligence/*`, `composer/command/execute`, ...) are unchanged: they are Composer's own.

### 4. Docker

```bash
docker compose up -d
```

The server then listens on port 8433 and answers only programs on the Docker host itself. A client on another machine gets
"connection refused" until you set the host when you start it:

```bash
MCP_HOST=0.0.0.0 docker compose up -d
```

That opens it to every address of the Docker host. It has no login, so anyone who can reach port 8433 can drive the Composer.
Use the address of one network interface instead of `0.0.0.0` where you can.

### 5. Configure Claude Code

Add to your Claude Code MCP config (`~/.claude/settings.json` or project `.claude/settings.json`). Use `localhost` when the server
runs on the same machine; for another machine, first open the server as described above. The port is 8430 unless you set
`MCP_PORT`, and 8433 with the compose file:

```json
{
  "mcpServers": {
    "composer": {
      "type": "sse",
      "url": "http://localhost:8430/sse"
    }
  }
}
```

## Architecture

```
Claude Code (Mac)  --SSE/HTTP-->  MCP Server (mqtt-broker.local:8430)
                                      |
                                      +-- MQTT client (localhost:1883)
                                      |
                                      +-- Intelligence lifecycle (join/heartbeat/leave)
                                      |
                                      +-- Tool <-> bus message mapping
```

The MCP server IS a ComposeApp with dual-bus architecture:
- **Internal bus**: in-process tool state and correlations
- **External bus**: MQTT to localhost:1883 for Intelligence namespace traffic

## Tools

24 tools organized by workflow phase:

| Category | Tools |
|----------|-------|
| Observation | `get_state`, `get_layout`, `validate`, `get_namespaces` |
| Structure | `add_module`, `remove_module`, `add_widget`, `remove_widget`, `add_namespace` |
| Layout | `move_widget`, `resize_widget` |
| Config | `set_property` |
| Binding | `create_binding`, `modify_binding`, `remove_binding` |
| File | `save`, `load`, `export` |
| Batch | `batch_begin`, `batch_end` |
| Intent | `declare_intent`, `suggest` |
| Monitor | `bus_status`, `publish_raw` |

All tools use the `composer_` prefix (e.g., `composer_add_widget`), and each acts on the Composer app on this instance's one bus.
