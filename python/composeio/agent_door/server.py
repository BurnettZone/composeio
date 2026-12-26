"""The door as an MCP server over stdio (Q-DOOR-MCP-TRANSPORT): one process per agent.

The agent's own harness starts it as its child (`composeio-agent-door --config door.yaml`); it
opens no listening port. stdout carries MCP and nothing else: logging goes to stderr. The MCP
library is composeio's optional extra `mcp`, imported only here.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys

from composeio.agent_door.config import DoorConfigError, load_config
from composeio.agent_door.door import Door, tool_schemas

logger = logging.getLogger("composeio.agent_door")


def _text(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False, default=str)


def serve(door: Door) -> None:
    """Serve `door`'s tools on stdin and stdout until the client closes them."""
    import anyio
    import mcp.types as types
    from mcp.server.lowlevel import Server
    from mcp.server.stdio import stdio_server

    server = Server("composeio-agent-door")

    @server.list_tools()
    async def list_tools() -> list:
        return [types.Tool(**t) for t in tool_schemas()]

    # validate_input=False: the door's own check answers `bad-argument`, with its own text.
    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict) -> list:
        return [types.TextContent(type="text", text=_text(door.call_tool(name, arguments)))]

    async def run() -> None:
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())

    anyio.run(run)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="composeio-agent-door",
                                     description="One agent's door to its ComposeBuses, over MCP stdio.")
    parser.add_argument("--config", required=True, help="door.yaml: agent, instance, buses")
    opts = parser.parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    try:
        config = load_config(opts.config)
    except (OSError, DoorConfigError) as exc:
        print(f"composeio-agent-door: {exc}", file=sys.stderr)
        return 2
    door = Door(config)
    door.start()
    try:
        serve(door)
    finally:
        door.stop()
    return 0
