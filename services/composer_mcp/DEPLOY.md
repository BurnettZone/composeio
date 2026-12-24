# Deploying the Composer MCP server to mqtt-broker.local

## Prerequisites

- SSH access to `mqtt-broker.local` as your deploy user (`$USER` in the commands below; passwordless sudo)
- Docker running on the target (verified: Docker 29.2.1)
- Mosquitto MQTT broker on port 1883 (systemd service, configured with `allow_anonymous true` on `0.0.0.0`: it has no login, so anyone who can reach port 1883 can read and write everything on the bus)

## Port Assignment

The MCP server runs on **port 8433**. This is set via the `MCP_PORT` environment variable in `docker-compose.yml`.

Ports 8420-8425 are used by other ComposeIO services (bus_storage, document_store, etc.).
Ports 8430-8432 are used by Haven services.
Port 8433 is the first free port in the ComposeIO range.

If port 8433 is taken, check available ports:
```bash
ssh mqtt-broker.local "ss -tlnp | grep '0.0.0.0' | awk '{print \$4}' | sed 's/.*://' | sort -n"
```

## Who can reach it

The server has no login, so `docker-compose.yml` starts it on the target machine only (`MCP_HOST=127.0.0.1`). A client on another machine gets "connection refused". To use it from another machine, start it with `MCP_HOST=0.0.0.0`, as in step 3 below. That opens it to every address of the target, and anyone who can reach port 8433 can then drive the Composer.

## Bus Identity

Set `BUS_ID` in `docker-compose.yml` to the id of the bus this instance serves (default `composeio-dev`). Run one instance per bus, each on its own port. The MQTT client id is derived from it (`composer-mcp-<BUS_ID>-<host>-<pid>`).

## Deployment Steps

### 1. Copy source files to target

```bash
# From the project root (where this file lives)
rsync -av --exclude='__pycache__' --exclude='*.pyc' \
  . mqtt-broker.local:~/composeio/services/composer_mcp/

# Copy the composeio Python library (dependency, not on PyPI)
rsync -av --exclude='__pycache__' --exclude='*.pyc' \
  ../../python/ mqtt-broker.local:~/composeio/python/
```

### 2. Build the Docker image on the target

```bash
ssh mqtt-broker.local "cd ~/composeio/services/composer_mcp && bash build.sh"
```

`build.sh` copies the composeio library into the Docker build context, builds the image as `composer-mcp:latest`, then cleans up.

### 3. Deploy

For clients on the target itself:

```bash
ssh mqtt-broker.local "cd ~/composeio/services/composer_mcp && docker compose up -d"
```

For clients on other machines, which steps 4 and 5 assume:

```bash
ssh mqtt-broker.local "cd ~/composeio/services/composer_mcp && MCP_HOST=0.0.0.0 docker compose up -d"
```

### 4. Verify

```bash
# Check container is running
ssh mqtt-broker.local "docker ps --filter name=composer-mcp"

# Check logs: "composer_mcp listens on 127.0.0.1:8433 (this machine only)", or one WARNING with 0.0.0.0:8433 and "no login"
ssh mqtt-broker.local "docker logs composer-mcp 2>&1 | grep 'composer_mcp listens on'"

# From your machine (needs MCP_HOST=0.0.0.0). "Connection refused" means that the server listens on the target only.
# Test health endpoint (fallback mode only)
curl -s http://mqtt-broker.local:8433/health

# Test SSE endpoint
curl -s -N http://mqtt-broker.local:8433/sse &
# Should receive an "endpoint" event with a session-specific messages URL
```

### 5. Configure Claude Code

Add to `~/.claude/settings.json` (or project `.claude/settings.json`):

```json
{
  "mcpServers": {
    "composer": {
      "type": "sse",
      "url": "http://mqtt-broker.local:8433/sse"
    }
  }
}
```

## Rebuild After Code Changes

```bash
# Re-copy changed files
rsync -av --exclude='__pycache__' --exclude='*.pyc' \
  . mqtt-broker.local:~/composeio/services/composer_mcp/
rsync -av --exclude='__pycache__' --exclude='*.pyc' \
  ../../python/ mqtt-broker.local:~/composeio/python/

# Rebuild and redeploy
ssh mqtt-broker.local "cd ~/composeio/services/composer_mcp && \
  bash build.sh && \
  docker compose down && \
  MCP_HOST=0.0.0.0 docker compose up -d"   # without MCP_HOST it listens on the target only
```

## Troubleshooting

**Port already in use**: Check `ss -tlnp | grep 8433` on the target. Change `MCP_PORT` in `docker-compose.yml` if needed.

**MQTT not connecting**: Verify Mosquitto is running (`systemctl status mosquitto`) and bound to `0.0.0.0:1883` (check `/etc/mosquitto/conf.d/composeio.conf`).

**Container crash loop**: `docker logs composer-mcp 2>&1 | tail -30` for the traceback.

**MCP SDK mode vs fallback**: The container doesn't include the `mcp` Python SDK. It runs in fallback aiohttp mode. This is functionally equivalent — same SSE/JSON-RPC 2.0 interface. To enable SDK mode, add `mcp>=1.0 starlette uvicorn` to `requirements.txt` and rebuild.
