"""The apps a bus announces, read from their dictionaries alone ([REQ-DOOR-DISCOVER]).

CMP-DOOR-DIRECTORY. The latest retained `_dict/<app_id>` (or, for a plug-in-hosted app,
`plugins/<domain>/_dict/<app_id>`, Q-DOOR-HOSTED-DICT-PLACE) is kept per app. An app is listed
while its latest entry is not `gone` and the bus finds its node alive (`node_is_alive` of the
entry's `bus_id`, the kernel's three-intervals rule). The door never imports an app, and holds no
app id, command name or namespace of one ([REQ-DOOR-GENERIC-DRIVE]).
"""
from __future__ import annotations

DICT_VERSION = 1


def dict_app(topic: str) -> str | None:
    """The app id of a dictionary entry's topic, or None when the topic is not one."""
    parts = topic.split("/")
    if len(parts) == 2 and parts[0] == "_dict":
        return parts[1]
    if len(parts) == 4 and parts[0] == "plugins" and parts[2] == "_dict":
        return parts[3]
    return None


class Directory:
    def __init__(self, bus):
        self._bus = bus
        self.entries: dict[str, dict] = {}

    def note(self, topic: str, value) -> list[str]:
        """Keep `value` if it is a dictionary entry of v 1; give the topics of its tells, so the
        door's bus declares them commands, as the app's own does."""
        app = dict_app(topic)
        if app is None or not isinstance(value, dict) or value.get("v") != DICT_VERSION:
            return []
        if value.get("app") != app or not isinstance(value.get("commands"), list):
            return []
        self.entries[app] = value
        return [c["topic"] for c in value["commands"]
                if isinstance(c, dict) and c.get("kind") == "tell" and isinstance(c.get("topic"), str)]

    def live(self, app: str) -> dict | None:
        entry = self.entries.get(app)
        if entry is None or entry.get("gone") or not self._bus.node_is_alive(str(entry.get("bus_id"))):
            return None
        return entry

    def list_apps(self) -> list[dict]:
        out = []
        for app in sorted(self.entries):
            entry = self.live(app)
            if entry is not None:
                out.append({"app": app, "digest": entry.get("digest"), "revision": entry.get("revision"),
                            "commands": len(entry["commands"])})
        return out

    def describe(self, app: str, view: str) -> list[dict] | None:
        entry = self.live(app)
        if entry is None:
            return None
        return [_described(c, view) for c in entry["commands"] if isinstance(c, dict)]


def _described(command: dict, view: str) -> dict:
    out = {"name": command.get("name"), "kind": command.get("kind")}
    where = "topic" if command.get("kind") == "tell" else "verb"
    out[where] = command.get(where)
    out["agent_callable"] = command.get("agent_callable", True)
    if view == "agent":
        out["line"] = command.get("line")
    else:
        out.update(human=command.get("human"), args=command.get("args", []))
    return out
