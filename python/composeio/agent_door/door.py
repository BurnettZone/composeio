"""The agent's door: the tools, their arguments and their refusals ([API-DOOR-TOOLS]).

One Door serves one agent on every bus of its configuration. The tool layer is transport-free:
`Door.call_tool(name, arguments)` is what the MCP server calls (composeio.agent_door.server) and
what a host that embeds the door calls. A result is `{ok: true, ...}` or
`{ok: false, refusal, text}`; the refusal codes are closed. Build step 1 has six tools; `call`
(an ask, through layer 1) joins in build step 2 (DEC-DOOR-SPEC-SPLIT), and `managers`, a layer 1
host per bus that an embedding host passes, is its seam.
"""
from __future__ import annotations

import json
import logging

from composeio.agent_door.attachment import BusAttachment
from composeio.agent_door.filter import ACTIONS, rule_of
from composeio.agent_door.observer import matches, page, pattern_rule
from composeio.app_dictionary import topic_rule

logger = logging.getLogger("composeio.agent_door")

REFUSALS = ("bad-argument", "unknown-bus", "not-attached", "unknown-app", "bus-refused",
            "too-large", "contested")
MODES = ("names", "state", "log", "recent", "inbox")
_BUS = {"type": "string", "description": "the id of one configured bus (list_buses)"}
_PATTERN = {"type": "string", "description": "a name, MQTT + and #, or the bus's prefix/* and *"}

#: name -> (description, properties, required). ONE table: the MCP schemas and the argument check.
TOOLS: dict[str, tuple] = {
    "list_buses": ("Every configured bus: id, whether it is connected, its status.", {}, ()),
    "emit": ("Publish one message on a bus, stamped agent-<id> by the door.",
             {"bus": _BUS, "topic": {"type": "string"}, "value": {"description": "any JSON value"}},
             ("bus", "topic", "value")),
    "observe": ("Read (pull) any traffic of a bus by any pattern: names, state, log, recent "
                "(the door's history since attach) or inbox (what a queue rule selected).",
                {"bus": _BUS, "pattern": _PATTERN, "mode": {"type": "string", "enum": list(MODES)},
                 "after": {"type": "integer", "description": "the cursor of the previous page"}},
                ("bus",)),
    "subscribe": ("Set or remove one rule of the agent's default-deny filter: queue, notice or drop.",
                  {"bus": _BUS, "pattern": _PATTERN, "action": {"type": "string", "enum": list(ACTIONS)},
                   "notice_kind": {"type": "string"}, "rate_per_min": {"type": "integer"}},
                  ("bus", "pattern", "action")),
    "list_apps": ("The apps that announce a command dictionary on a bus.", {"bus": _BUS}, ("bus",)),
    "describe": ("One app's commands: the agent view (one line each) or the human view.",
                 {"bus": _BUS, "app": {"type": "string"},
                  "view": {"type": "string", "enum": ["agent", "human"]}},
                 ("bus", "app")),
}
_TYPES = {"string": str, "integer": int}


def json_bytes(value) -> int:
    """D-12's measure of an emitted value: its JSON in UTF-8 BYTES, not characters."""
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def tool_schemas() -> list[dict]:
    """The MCP descriptors of the tools, derived from TOOLS."""
    return [{"name": name, "description": doc,
             "inputSchema": {"type": "object", "properties": props, "required": list(required)}}
            for name, (doc, props, required) in TOOLS.items()]


def argument_rule(name: str, arguments) -> str:
    """Why `arguments` don't fit tool `name` ("" when they do): unknown, missing, wrong type."""
    if not isinstance(arguments, dict):
        return "the arguments are an object"
    _doc, props, required = TOOLS[name]
    unknown = sorted(set(arguments) - set(props))
    missing = [r for r in required if r not in arguments]
    if unknown or missing:
        return f"unknown argument(s) {unknown}" if unknown else f"missing argument(s) {missing}"
    for key, value in arguments.items():
        kind, allowed = _TYPES.get(props[key].get("type")), props[key].get("enum")
        if kind and (not isinstance(value, kind) or isinstance(value, bool)):
            return f"{key} is a {props[key]['type']}"
        if allowed and value not in allowed:
            return f"{key} is one of {allowed}"
    return ""


def refused(code: str, text: str) -> dict:
    return {"ok": False, "refusal": code, "text": text}


class Door:
    """One agent's door. `start()` attaches every configured bus; `stop()` leaves them."""

    def __init__(self, config, managers=None):
        self.config = config
        self.managers = dict(managers or {})    # build step 2: a layer 1 host per bus id
        self.refusals: dict[str, int] = {}
        self.attachments: dict[str, BusAttachment] = {}
        for bus_config in config.buses:
            attachment = BusAttachment(config, bus_config)
            attachment.refusals = self.refusals
            self.attachments[bus_config.id] = attachment

    def start(self) -> None:
        for attachment in self.attachments.values():
            attachment.attach()

    def stop(self) -> None:
        for attachment in self.attachments.values():
            attachment.detach()

    def contested(self) -> bool:
        return any(a.identity.still_contested(a.bus) for a in self.attachments.values() if a.transport)

    def call_tool(self, name: str, arguments=None) -> dict:
        """One tool call. Never raises for a caller's mistake: it is a refusal."""
        if name not in TOOLS:
            return self._refuse("bad-argument", f"no tool {name!r}; the tools are {list(TOOLS)}")
        if self.contested():
            return self._refuse("contested", f"another instance of agent {self.config.agent!r} holds "
                                             "this id; this door is refused (agent/<id>/contested)")
        arguments = {} if arguments is None else arguments
        why = argument_rule(name, arguments)
        if why:
            return self._refuse("bad-argument", why)
        if name == "list_buses":
            return self._list_buses()
        attachment = self.attachments.get(arguments["bus"])
        if attachment is None:
            return self._refuse("unknown-bus", f"no bus {arguments['bus']!r}; the buses are {list(self.attachments)}")
        if not attachment.connected:
            return self._refuse("not-attached", f"bus {attachment.id!r} is not connected; nothing is queued")
        return getattr(self, f"_{name}")(attachment, arguments)

    def _refuse(self, code: str, text: str) -> dict:
        self.refusals[code] = self.refusals.get(code, 0) + 1
        return refused(code, text)

    # --- the tools ------------------------------------------------------------------------ #
    def _list_buses(self) -> dict:
        buses = []
        for attachment in self.attachments.values():
            own = attachment.bus.status()
            buses.append({"id": attachment.id, "connected": attachment.connected,
                          "status": {"bus_id": own["bus_id"], "namespaces": len(own["namespaces"]),
                                     "messages": own["message_count"], "transports": own["transports"],
                                     "door": attachment.status()}})
        return {"ok": True, "buses": buses}

    def _emit(self, attachment, args) -> dict:
        topic, value = args["topic"], args["value"]
        why = topic_rule(topic)
        if why:
            return self._refuse("bad-argument", f"topic: {why}")
        try:
            size = json_bytes(value)
        except (TypeError, ValueError) as exc:
            return self._refuse("bad-argument", f"value is not JSON: {exc}")
        if size > self.config.limits.emit_bytes:
            return self._refuse("too-large", f"value is {size} bytes, over {self.config.limits.emit_bytes}")
        ns = attachment.bus.get_namespace(topic)
        if ns is not None and not ns.check_publish_access(attachment.stamp.source):
            return self._refuse("bus-refused", f"the bus lets no {attachment.stamp.source} publish {topic!r}")
        try:
            attachment.stamp.publish(topic, value)
        except ValueError as exc:
            return self._refuse("bus-refused", str(exc))
        return {"ok": True, "bus": attachment.id, "topic": topic, "src": attachment.stamp.source}

    def _observe(self, attachment, args) -> dict:
        pattern, mode, after = args.get("pattern", "#"), args.get("mode", "state"), args.get("after", 0)
        why = pattern_rule(pattern)
        if why:
            return self._refuse("bad-argument", f"pattern: {why}")
        with attachment.lock:
            entries, dropped = _observed(attachment, mode, pattern, after)
        shown, truncated, oversize = page(entries, self.config.limits)
        return {"ok": True, "bus": attachment.id, "mode": mode, "entries": shown, "truncated": truncated,
                "page_bound_exceeded": oversize, "after": shown[-1]["seq"] if shown else after,
                "dropped": dropped}

    def _subscribe(self, attachment, args) -> dict:
        rule, why = rule_of(args["pattern"], args["action"], args.get("notice_kind"), args.get("rate_per_min"))
        if why:
            return self._refuse("bad-argument", why)
        with attachment.lock:
            state = attachment.filter.with_rule(rule)
            attachment.stamp.publish(attachment.identity.topic("rules"), state)
            if attachment.filter.rules != state["rules"]:
                return self._refuse("bus-refused", "the bus did not take the rules state")
            attachment.publish_status()
        return {"ok": True, "bus": attachment.id, "rule": rule, "rules": state["rules"]}

    def _list_apps(self, attachment, args) -> dict:
        with attachment.lock:
            return {"ok": True, "bus": attachment.id, "apps": attachment.directory.list_apps()}

    def _describe(self, attachment, args) -> dict:
        view = args.get("view", "agent")
        with attachment.lock:
            commands = attachment.directory.describe(args["app"], view)
        if commands is None:
            return self._refuse("unknown-app", f"no live app {args['app']!r} announces a dictionary on {attachment.id!r}")
        return {"ok": True, "bus": attachment.id, "app": args["app"], "view": view, "commands": commands}


def _observed(attachment, mode: str, pattern: str, after: int) -> tuple[list, dict]:
    """The entries of one mode, cursor-ordered, and what the rings or the inbox dropped."""
    if mode in ("recent", "log"):
        return attachment.observer.entries(pattern, after, ("log_entry",) if mode == "log" else ())
    if mode == "inbox":
        kept = [e for e in attachment.inbox.entries(after) if matches(pattern, e["topic"])]
        return kept, {"inbox": attachment.inbox.dropped}
    names = sorted(n for n in attachment.bus.namespaces if matches(pattern, n))
    if mode == "names":
        engines = attachment.observer.engines
        rows = [{"topic": n, "engine": engines.get(n) or attachment.bus.namespaces[n].state_engine.engine_type}
                for n in names]
    else:
        rows = [{"topic": n, "value": v} for n in names if (v := attachment.bus.get_state(n)) is not None]
    return [dict(r, seq=i) for i, r in enumerate(rows, 1) if i > after], {}
