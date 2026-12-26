"""The agent's door: one pull-based MCP server per agent, on one or more ComposeBuses.

[SPEC:CXC-AGENT-DOOR] (spec 103, build step 1). An agent lists the buses and the apps on them,
reads an app's command dictionary, emits (stamped `agent-<id>` by the door, never by the agent),
pulls any traffic by any pattern, and subscribes through its own default-deny filter, whose
urgent matches leave as notices for the host. ComposeIO never writes into a session.

    from composeio.agent_door import Door, load_config
    door = Door(load_config("door.yaml")); door.start()
    door.call_tool("list_apps", {"bus": "shop"})

or, as the agent's MCP server over stdio: `composeio-agent-door --config door.yaml`.
"""
from composeio.agent_door.config import BusConfig, DoorConfig, DoorConfigError, Limits, load_config, make_config
from composeio.agent_door.door import REFUSALS, TOOLS, Door, tool_schemas

__all__ = ["BusConfig", "Door", "DoorConfig", "DoorConfigError", "Limits", "REFUSALS", "TOOLS",
           "load_config", "make_config", "tool_schemas"]
