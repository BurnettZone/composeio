"""`python -m composeio.agent_door --config door.yaml`: the door as an MCP server over stdio."""
import sys

from composeio.agent_door.server import main

sys.exit(main())
