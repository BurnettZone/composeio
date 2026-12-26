"""The agent's door: one test per scenario of build step 1, the refusals, and their controls.

[SPEC:CXC-AGENT-DOOR] (spec 103). The door reaches each test bus through the transport registry
(`type: door-hub`), exactly as it reaches an MQTT broker, so no door code knows the test medium.
A refusal's check is a function of its own; `test_negative_control` runs it with a fault planted,
where it MUST fail. The real-broker test and the stdio test need mosquitto and the `mcp` extra.
"""
from __future__ import annotations

import ast
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from . import _door_hub
from ._door_hub import Hub

from composeio import agent_door, transport_registry
from composeio.agent_door import Door, Limits, make_config
from composeio.agent_door import attachment as attachment_module
from composeio.agent_door import directory as directory_module
from composeio.agent_door import door as door_module
from composeio.agent_door.filter import Filter
from composeio.agent_door.observer import page as observer_page
from composeio.app import ArgSpec, ComposeApp
from composeio.bus import ComposeIOBus
from composebus.bus import DEFAULT_PLUGINS

DOOR_DIR = Path(agent_door.__file__).resolve().parent
RESERVED_ROOTS = {"_dict", "agent", "notice", "verbs", "replies", "_bus", "plugins"}
FAST = Limits(settle_s=0.0)
Failed = pytest.fail.Exception


@pytest.fixture(autouse=True)
def _hub_transport(monkeypatch):
    monkeypatch.setitem(transport_registry._FACTORIES, "door-hub", _door_hub.hub_factory)
    _door_hub.HUBS.clear()
    yield
    _door_hub.HUBS.clear()


def hubs(*names):
    for name in names:
        _door_hub.HUBS[name] = Hub()
    return [_door_hub.HUBS[n] for n in names]


def door(*bus_names, agent="a1", instance="i1", limits=FAST):
    config = make_config({"agent": agent, "instance": instance, "buses": [
        {"id": n, "transport": {"type": "door-hub", "hub": n}} for n in bus_names]}, limits)
    made = Door(config)
    made.start()
    return made


def peer(hub, name="peer"):
    bus = ComposeIOBus(bus_id=name)
    bus.attach_connector(hub.port(name), "global")
    bus.start(announce_time=False)
    return bus


class Lamp(ComposeApp):
    """A fixture app defined only in this test file: one tell."""

    APP_ID = "lamp"

    def __init__(self, app_id=None):
        super().__init__(app_id)
        self.seen = []

    def setup(self):
        self.command("set_level", [ArgSpec("level", "int", human="The level.", min=0, max=10)],
                     human="Sets the lamp's level.", agent="set the lamp level")

    def on_command(self, name, args, caller):
        self.seen.append((name, args, caller))


def app_on(hub, app):
    app.connect_transport_instance("hub", hub.port(app._app_id))
    app.start()
    return app


def ok(result):
    assert result["ok"], result
    return result


def refused(result, code):
    assert result == {"ok": False, "refusal": code, "text": result.get("text")} and result["text"], result


def from_agent(hub, agent="agent-a1"):
    return [m for m in hub.log if m["src"] == agent]


def _sources(directory: Path = DOOR_DIR) -> dict[str, str]:
    return {p.name: p.read_text() for p in sorted(directory.glob("*.py"))}


# --------------------------------------------------------------------------------------- #
# REQ-DOOR-GENERIC-DRIVE
# --------------------------------------------------------------------------------------- #
def topic_literals(sources: dict[str, str]) -> list[str]:
    """Every string in the door's code that looks like a bus name, outside its reserved roots.
    Docstrings and texts with spaces are prose; an f-string counts by its leading constant."""
    bad = []
    for name, text in sources.items():
        tree = ast.parse(text)
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef)) and n.body
                and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
        docs |= {id(v) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values}
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                head = node.values[0].value if node.values and isinstance(node.values[0], ast.Constant) else ""
                cands = [head] if "/" in str(head) else []
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
                cands = [node.value]
            else:
                continue
            for c in cands:
                if c.strip("/") and not any(ch.isspace() for ch in c) and "/" in c \
                        and c.split("/")[0] not in RESERVED_ROOTS:
                    bad.append(f"{name}: {c!r}")
    return bad


def _check_generic_drive():
    (hub,) = hubs("shop")
    agent = door("shop")
    lamp = app_on(hub, Lamp())
    apps = ok(agent.call_tool("list_apps", {"bus": "shop"}))["apps"]
    assert [(a["app"], a["commands"]) for a in apps] == [("lamp", 1)]
    lines = [c["line"] for c in ok(agent.call_tool("describe", {"bus": "shop", "app": "lamp"}))["commands"]]
    assert lines == ["set_level(level:int[0..10]) — set the lamp level"]
    ok(agent.call_tool("emit", {"bus": "shop", "topic": "lamp/cmd/set_level", "value": {"level": 3}}))
    assert lamp.seen == [("set_level", {"level": 3}, "agent-a1")]
    assert topic_literals(_sources()) == []
    lamp.stop(), agent.stop()


def test_scen_door_generic_drive_fixture_app():
    assert Lamp.__module__ == __name__          # the app lives in this test file, not in the door
    _check_generic_drive()


# --------------------------------------------------------------------------------------- #
# REQ-DOOR-BUS-SCOPE
# --------------------------------------------------------------------------------------- #
def _check_bus_scope():
    a, b = hubs("a", "b")
    agent = door("a", "b")
    ok(agent.call_tool("emit", {"bus": "a", "topic": "x/y", "value": 1}))
    refused(agent.call_tool("emit", {"topic": "x/y", "value": 2}), "bad-argument")
    refused(agent.call_tool("emit", {"bus": "c", "topic": "x/y", "value": 3}), "unknown-bus")
    assert [m["val"] for m in a.messages(namespace="x/y")] == [1]
    assert b.messages(namespace="x/y") == []
    buses = ok(agent.call_tool("list_buses"))["buses"]
    assert [(x["id"], x["connected"]) for x in buses] == [("a", True), ("b", True)]
    agent.stop()


def test_scen_door_bus_scope_same_topic_two_buses():
    _check_bus_scope()


def _check_not_attached(monkeypatch):
    monkeypatch.setitem(transport_registry._FACTORIES, "door-down", lambda spec, app_id: None)
    config = make_config({"agent": "a1", "instance": "i1", "buses": [
        {"id": "gone", "transport": {"type": "door-down"}}]}, FAST)
    agent = Door(config)
    agent.start()
    refused(agent.call_tool("emit", {"bus": "gone", "topic": "x/y", "value": 1}), "not-attached")
    refused(agent.call_tool("observe", {"bus": "gone"}), "not-attached")


def test_a_bus_that_is_not_connected_refuses_and_queues_nothing(monkeypatch):
    _check_not_attached(monkeypatch)


# --------------------------------------------------------------------------------------- #
# REQ-DOOR-EMIT-STAMP
# --------------------------------------------------------------------------------------- #
PUBLISH_CALLS = {"publish_state", "publish_event", "publish_log", "publish_entry", "forward",
                 "send_message", "publish_foreign", "publish_heartbeat", "send"}


def publish_sites(sources: dict[str, str]) -> list[str]:
    """Every call of a publishing method in the door outside stamp.py: there must be none."""
    out = []
    for name, text in sources.items():
        for node in ast.walk(ast.parse(text)):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in PUBLISH_CALLS and name != "stamp.py"):
                out.append(f"{name}:{node.lineno} {node.func.attr}")
    return out


def _check_stamp():
    (hub,) = hubs("shop")
    host = app_on(hub, ComposeApp("host-1"))        # the process the door is hosted in
    lamp = app_on(hub, Lamp())
    agent = door("shop")
    ok(agent.call_tool("emit", {"bus": "shop", "topic": "lamp/cmd/set_level", "value": {"level": 1}}))
    before = len(hub.log)
    refused(agent.call_tool("emit", {"bus": "shop", "topic": "lamp/cmd/set_level",
                                     "value": {"level": 2}, "src": "x"}), "bad-argument")
    assert len(hub.log) == before
    assert lamp.seen == [("set_level", {"level": 1}, "agent-a1")]
    assert publish_sites(_sources()) == []
    host.stop(), lamp.stop(), agent.stop()


def test_scen_door_emit_stamp_caller_is_the_agent():
    _check_stamp()


def _check_too_large(limits=FAST):
    (hub,) = hubs("shop")
    agent = door("shop", limits=limits)
    refused(agent.call_tool("emit", {"bus": "shop", "topic": "x/big", "value": "v" * 65535}), "too-large")
    ok(agent.call_tool("emit", {"bus": "shop", "topic": "x/big", "value": "v" * 65534}))  # 65536 with quotes
    assert len(hub.messages(namespace="x/big")) == 1
    agent.stop()


def test_an_emitted_value_over_d12_is_too_large():
    _check_too_large()


def _check_too_large_counts_utf8_bytes():
    """D-12 is UTF-8 BYTES: 40,000 x "e-acute" is 40,002 characters and 80,002 bytes."""
    (hub,) = hubs("shop")
    agent = door("shop")
    refused(agent.call_tool("emit", {"bus": "shop", "topic": "x/big", "value": "\u00e9" * 40000}), "too-large")
    ok(agent.call_tool("emit", {"bus": "shop", "topic": "x/big", "value": "\u00e9" * 32766}))  # 65,534 bytes
    assert len(hub.messages(namespace="x/big")) == 1
    agent.stop()


def test_too_large_counts_utf8_bytes_not_characters():
    _check_too_large_counts_utf8_bytes()


def _check_bus_refused():
    (hub,) = hubs("shop")
    agent = door("shop")
    agent.attachments["shop"].bus.register_namespace("x/locked", "json", access_publish=["someone"])
    refused(agent.call_tool("emit", {"bus": "shop", "topic": "x/locked", "value": 1}), "bus-refused")
    assert hub.messages(namespace="x/locked") == []
    agent.stop()


def test_a_publish_the_bus_does_not_allow_is_bus_refused():
    _check_bus_refused()


# --------------------------------------------------------------------------------------- #
# REQ-DOOR-OBSERVE
# --------------------------------------------------------------------------------------- #
def _check_observe_bounds():
    (hub,) = hubs("shop")
    agent = door("shop")
    sender = peer(hub)
    for i in range(300):
        sender.publish_event("x/kib", "tick", data={"i": i, "pad": "p" * 1024}, source="peer")
    first = ok(agent.call_tool("observe", {"bus": "shop", "pattern": "x/kib", "mode": "recent"}))
    size = sum(len(json.dumps(e, default=str).encode()) for e in first["entries"])
    assert 0 < len(first["entries"]) <= 50 and size <= 32768 and first["truncated"] is True
    assert first["dropped"] == {"x/kib": 200}
    assert len(agent.attachments["shop"].observer.rings["x/kib"].items) == 100
    nxt = ok(agent.call_tool("observe", {"bus": "shop", "pattern": "x/kib", "mode": "recent",
                                         "after": first["after"]}))
    assert nxt["entries"][0]["seq"] > first["entries"][-1]["seq"]
    assert nxt["entries"][0]["data"]["i"] == first["entries"][-1]["data"]["i"] + 1
    agent.stop()


def test_scen_door_observe_bounds():
    _check_observe_bounds()


def _check_page_bound_exceeded():
    """One message over the page's byte bound comes back ALONE, whole, flagged; never cut."""
    (hub,) = hubs("shop")
    agent = door("shop")
    sender = peer(hub)
    big = "v" * 60000
    for value in ("a", big, "b"):
        sender.publish_state("x/big", value, source="peer")
    pages, after = [], 0
    for _ in range(3):
        got = ok(agent.call_tool("observe", {"bus": "shop", "pattern": "x/big", "mode": "recent", "after": after}))
        pages.append(([e["value"] for e in got["entries"]], got["truncated"], got.get("page_bound_exceeded")))
        after = got["after"]
    assert pages == [(["a"], True, False), ([big], True, True), (["b"], False, False)]
    agent.stop()


def test_scen_door_observe_page_bound_exceeded():
    _check_page_bound_exceeded()


def test_scen_door_observe_pull_any_pattern():
    (hub,) = hubs("shop")
    agent = door("shop")
    ok(agent.call_tool("subscribe", {"bus": "shop", "pattern": "a/b/#", "action": "queue"}))
    sender = peer(hub)
    for i in range(5):
        sender.publish_state("c/d", i, source="peer")
    for pattern in ("c/#", "#"):
        got = ok(agent.call_tool("observe", {"bus": "shop", "pattern": pattern, "mode": "recent"}))
        assert [e["value"] for e in got["entries"] if e["topic"] == "c/d"] == [0, 1, 2, 3, 4]
    assert ok(agent.call_tool("observe", {"bus": "shop", "mode": "inbox"}))["entries"] == []
    assert not any(m["ns"].startswith("notice/") for m in hub.log)
    names = ok(agent.call_tool("observe", {"bus": "shop", "pattern": "c/+", "mode": "names"}))
    assert [e["topic"] for e in names["entries"]] == ["c/d"]
    state = ok(agent.call_tool("observe", {"bus": "shop", "pattern": "c/*", "mode": "state"}))
    assert [(e["topic"], e["value"]) for e in state["entries"]] == [("c/d", 4)]
    agent.stop()


def test_scen_door_observe_bus_cap_and_restart():
    # Only the per-bus cap is lowered, and EIGHT
    # busy topics, each inside D-03/D-04's per-topic bounds, together reach it (one topic alone
    # never can: its ring stops at 256 KiB).
    limits = Limits(settle_s=0.0, bus_bytes=1 << 20)
    (hub,) = hubs("shop")
    agent = door("shop", limits=limits)
    sender = peer(hub)
    sender.publish_event("x/quiet", "once", data={"early": True}, source="peer")
    for i in range(256):
        sender.publish_event(f"x/busy/{i % 8}", "tick", data={"i": i, "pad": "b" * 8192}, source="peer")
    observer = agent.attachments["shop"].observer
    assert not observer.rings["x/quiet"].items
    assert observer.rings["x/quiet"].dropped == 1
    assert observer.total_bytes <= limits.bus_bytes
    kept = sorted(e["data"]["i"] for n in range(8) for _s, _z, e in observer.rings[f"x/busy/{n}"].items)
    assert kept == list(range(kept[0], 256)) and kept[0] > 0     # oldest first, across the bus
    agent.stop()
    again = door("shop", limits=limits)
    seen = ok(again.call_tool("observe", {"bus": "shop", "pattern": "#", "mode": "recent"}))["entries"]
    assert [e for e in seen if e["topic"].startswith("x/")] == []
    again.stop()


# --------------------------------------------------------------------------------------- #
# INV-DOOR-OBSERVE-BUS-EFFECT
# --------------------------------------------------------------------------------------- #
ATTACH_PUBLICATIONS = ["agent/a1/alive", "agent/a1/status"]


def _check_monitor_only():
    (hub,) = hubs("shop")
    agent = door("shop")
    app_on(hub, Lamp())
    calls = [("observe", {"bus": "shop", "pattern": "#", "mode": m})
             for m in ("names", "state", "log", "recent", "inbox")] + [
        ("list_buses", {}), ("list_apps", {"bus": "shop"}), ("describe", {"bus": "shop", "app": "lamp"}),
        ("describe", {"bus": "shop", "app": "nobody"}), ("observe", {"bus": "shop", "pattern": "a//b"})]
    for name, args in (calls * 2):
        agent.call_tool(name, args)
    assert [m["ns"] for m in from_agent(hub)] == ATTACH_PUBLICATIONS
    ok(agent.call_tool("emit", {"bus": "shop", "topic": "lamp/cmd/set_level", "value": {"level": 2}}))
    assert [m["ns"] for m in from_agent(hub)] == ATTACH_PUBLICATIONS + ["lamp/cmd/set_level"]
    agent.stop()


def test_scen_door_observe_bus_effect_monitor_only():
    _check_monitor_only()


# --------------------------------------------------------------------------------------- #
# REQ-DOOR-SUBSCRIBE-FILTER
# --------------------------------------------------------------------------------------- #
def _check_filter():
    (hub,) = hubs("shop")
    agent = door("shop")
    attachment = agent.attachments["shop"]
    now = [1000.0]
    attachment.filter.clock = lambda: now[0]
    ok(agent.call_tool("subscribe", {"bus": "shop", "pattern": "a/b/#", "action": "queue"}))
    ok(agent.call_tool("subscribe", {"bus": "shop", "pattern": "a/n/#", "action": "notice",
                                     "notice_kind": "alert", "rate_per_min": 6}))
    sender = peer(hub)
    sender.publish_state("a/c", "nobody asked", source="peer")
    for i in range(300):
        sender.publish_state("a/b/x", i, source="peer")
    for i in range(100):
        sender.publish_state("a/n/x", i, source="peer")
    inbox = attachment.inbox
    assert len(inbox.items) == 256 and inbox.dropped == 44
    assert [e["value"] for _s, _z, e in inbox.items] == list(range(44, 300))
    assert not any(e["topic"] == "a/c" for _s, _z, e in inbox.items)
    notices = hub.messages(namespace="notice/agent-a1/alert")
    assert len(notices) == 6 and all(n["val"]["coalesced"] == 0 for n in notices)
    assert attachment.filter.dropped_by_rate == 94
    now[0] += 61.0
    sender.publish_state("a/n/x", 100, source="peer")
    assert hub.messages(namespace="notice/agent-a1/alert")[-1]["val"]["coalesced"] == 94
    refused(agent.call_tool("subscribe", {"bus": "shop", "pattern": "a/b/#", "action": "queue",
                                          "rate_per_min": 6}), "bad-argument")
    ok(agent.call_tool("subscribe", {"bus": "shop", "pattern": "a/b/#", "action": "remove"}))
    status = hub.retained["agent/a1/status"]["val"]
    assert status["dropped"] == {"rate": 94, "inbox": 44, "rings": status["dropped"]["rings"]}
    assert status["rules"] == 1 and status["notices"] == 7
    agent.stop()


def test_scen_door_subscribe_filter_default_deny_and_rate():
    _check_filter()


def test_the_rules_are_state_on_the_bus_and_a_restart_reads_them():
    (hub,) = hubs("shop")
    agent = door("shop")
    ok(agent.call_tool("subscribe", {"bus": "shop", "pattern": "q/#", "action": "queue"}))
    assert hub.retained["agent/a1/rules"]["val"] == {"v": 1, "rules": [{"pattern": "q/#", "action": "queue"}]}
    agent.stop()
    again = door("shop")
    peer(hub).publish_state("q/one", 1, source="peer")
    assert [e["topic"] for e in ok(again.call_tool("observe", {"bus": "shop", "mode": "inbox"}))["entries"]] == ["q/one"]
    again.stop()


# --------------------------------------------------------------------------------------- #
# REQ-DOOR-DISCOVER
# --------------------------------------------------------------------------------------- #
def _check_discover():
    (hub,) = hubs("shop")
    agent = door("shop")
    first, second = app_on(hub, Lamp("lamp-one")), app_on(hub, Lamp("lamp-two"))
    listed = ok(agent.call_tool("list_apps", {"bus": "shop"}))["apps"]
    own = [{"app": a._app_id, "digest": a.dictionary()["digest"], "revision": 1, "commands": 1}
           for a in (first, second)]
    assert listed == own
    first.stop()
    assert [a["app"] for a in ok(agent.call_tool("list_apps", {"bus": "shop"}))["apps"]] == ["lamp-two"]
    second._transports["hub"].up = False                      # killed: it says nothing more
    receiver = agent.attachments["shop"].bus._heartbeat_rx
    real = receiver._clock
    receiver._clock = lambda: real() + 16.0                   # the alive window (3 x 5 s) passes
    assert ok(agent.call_tool("list_apps", {"bus": "shop"}))["apps"] == []
    refused(agent.call_tool("describe", {"bus": "shop", "app": "lamp-one"}), "unknown-app")
    agent.stop()


def test_scen_door_discover_list_equals_announced():
    _check_discover()


def test_describe_human_view_carries_the_typed_args():
    (hub,) = hubs("shop")
    agent = door("shop")
    app_on(hub, Lamp())
    human = ok(agent.call_tool("describe", {"bus": "shop", "app": "lamp", "view": "human"}))["commands"][0]
    assert human["human"] == "Sets the lamp's level."
    assert human["args"] == [{"name": "level", "type": "int", "required": True, "min": 0, "max": 10,
                              "human": "The level."}]
    refused(agent.call_tool("describe", {"bus": "shop", "app": "lamp", "view": "robot"}), "bad-argument")
    agent.stop()


class Panel(Lamp):
    APP_ID = "panel"

    def setup(self):
        super().setup()
        self.command("reset", human="Resets the lamp.", agent="reset the lamp", agent_callable=False)


def _check_describe_agent_view():
    """The agent view carries kind, topic, agent_callable and the line ([REQ-DOOR-DISCOVER])."""
    (hub,) = hubs("shop")
    agent = door("shop")
    app_on(hub, Panel())
    by = {c["name"]: c for c in ok(agent.call_tool("describe", {"bus": "shop", "app": "panel"}))["commands"]}
    assert by["reset"].get("agent_callable") is False and by["set_level"].get("agent_callable") is True
    assert (by["set_level"]["kind"], by["set_level"]["topic"]) == ("tell", "panel/cmd/set_level")
    assert by["set_level"]["line"] == "set_level(level:int[0..10]) — set the lamp level"
    agent.stop()


def test_describe_agent_view_keeps_agent_callable():
    _check_describe_agent_view()


# --------------------------------------------------------------------------------------- #
# REQ-DOOR-SESSION-BOUNDARY
# --------------------------------------------------------------------------------------- #
SESSION_PATHS = ("pty", "ptycore", "subprocess", "channel", "inject", "tty", "pexpect")
SESSION_CALLS = {"system", "popen", "Popen", "execv", "execvp", "spawn", "send_foreign", "publish_foreign"}


def session_paths(sources: dict[str, str]) -> list[str]:
    out = []
    for name, text in sources.items():
        for node in ast.walk(ast.parse(text)):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [node.module or ""] + [a.name for a in node.names]
            out += [f"{name}: import {m}" for m in mods if any(p in m.lower() for p in SESSION_PATHS)]
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in SESSION_CALLS:
                out.append(f"{name}:{node.lineno} {node.func.attr}()")
    return out


def _check_session_boundary():
    (hub,) = hubs("shop")
    agent = door("shop")
    ok(agent.call_tool("subscribe", {"bus": "shop", "pattern": "plant/alarm", "action": "notice",
                                     "notice_kind": "escalation"}))
    before = len(from_agent(hub))
    peer(hub).publish_state("plant/alarm", "smoke", source="peer")
    after = from_agent(hub)[before:]
    assert [m["ns"] for m in after] == ["notice/agent-a1/escalation"]
    assert after[0]["val"]["match"]["topic"] == "plant/alarm"
    assert session_paths(_sources()) == []
    agent.stop()
    return after[0]


def test_scen_door_session_boundary_notice_only():
    frame = _check_session_boundary()
    reader = pytest.importorskip("compose_plugins.peers.frame")
    reader.read_frame(frame["ns"], frame["val"])      # a frame of the notices contract


def _check_notice_topic_is_the_stamp():
    """The notice topic uses the stamp form: notice/agent-<id>/<kind>, audience agent-<id>."""
    (hub,) = hubs("shop")
    agent = door("shop")
    ok(agent.call_tool("subscribe", {"bus": "shop", "pattern": "plant/#", "action": "notice",
                                     "notice_kind": "escalation"}))
    peer(hub).publish_state("plant/alarm", "smoke", source="peer")
    notices = [m for m in hub.log if m["ns"].startswith("notice/")]
    assert [(m["ns"], m["val"]["audience"]) for m in notices] == [("notice/agent-a1/escalation", "agent-a1")]
    agent.stop()


def test_the_notice_topic_uses_the_stamp():
    _check_notice_topic_is_the_stamp()


class _Stamp:
    source = "agent-a1"

    def __init__(self):
        self.sent = []

    def publish(self, topic, value):
        self.sent.append((topic, value))


def _check_coalesced_resets():
    """`coalesced` is the count rate-dropped SINCE THE LAST notice of the rule, not a total."""
    now, stamp = [0.0], _Stamp()
    f = Filter(Limits(), None, stamp, "agent-a1", clock=lambda: now[0])
    f.rules = [{"pattern": "a/#", "action": "notice", "notice_kind": "escalation", "rate_per_min": 1}]
    for i in range(3):
        f.apply("shop", {"seq": i + 1, "topic": "a/x", "src": "p"})
    for seq, at in ((10, 61.0), (11, 122.0)):
        now[0] = at
        f.apply("shop", {"seq": seq, "topic": "a/x", "src": "p"})
    assert [v["coalesced"] for _t, v in stamp.sent] == [0, 2, 0]
    assert f.dropped_by_rate == 2


def test_coalesced_is_the_count_since_the_last_notice():
    _check_coalesced_resets()


# --------------------------------------------------------------------------------------- #
# REQ-DOOR-AGENT-IDENTITY
# --------------------------------------------------------------------------------------- #
def _check_second_instance(second_instance="i2"):
    (hub,) = hubs("shop")
    first = door("shop", instance="i1")
    second = door("shop", instance=second_instance)
    contested = hub.retained.get("agent/a1/contested", {}).get("val", {})
    assert (contested.get("incumbent"), contested.get("arriving")) == ("i1", "i2")
    for name, args in (("list_buses", {}), ("observe", {"bus": "shop"}), ("emit", {"bus": "shop", "topic": "x/y", "value": 1})):
        refused(second.call_tool(name, args), "contested")
    ok(first.call_tool("emit", {"bus": "shop", "topic": "x/y", "value": 1}))
    assert hub.retained["agent/a1/alive"]["val"]["instance"] == "i1"
    second.stop()
    first.stop()
    back = door("shop", instance="i1")
    assert hub.retained["agent/a1/alive"]["val"]["instance"] == "i1"
    assert hub.retained["agent/a1/alive"]["val"]["alive"] is True
    ok(back.call_tool("list_buses"))
    back.stop()


def test_scen_door_agent_identity_second_instance():
    _check_second_instance()


def test_scen_door_agent_identity_crashed_incumbent():
    (hub,) = hubs("shop")
    first = door("shop", instance="i1")
    first.attachments["shop"].transport.up = False            # killed without stopping
    second = door("shop", instance="i2")
    refused(second.call_tool("list_buses"), "contested")
    identity = second.attachments["shop"].identity
    identity.clock = lambda: time.monotonic() + 16.0          # three heartbeat intervals pass
    receiver = second.attachments["shop"].bus._heartbeat_rx
    real = receiver._clock
    receiver._clock = lambda: real() + 16.0
    ok(second.call_tool("list_buses"))
    assert hub.retained["agent/a1/alive"]["val"]["instance"] == "i2"
    second.stop()


def test_the_launch_configuration_is_checked():
    for bad in ({"buses": [{"id": "a", "transport": {"type": "mqtt"}}]},
                {"agent": "a" * 60, "buses": [{"id": "a", "transport": {"type": "mqtt"}}]},
                {"agent": "a1", "buses": []},
                {"agent": "a1", "buses": [{"id": "A", "transport": {"type": "mqtt"}}]},
                {"agent": "a1", "buses": [{"id": "a", "transport": {"type": "mqtt"}}] * 2}):
        with pytest.raises(agent_door.DoorConfigError):
            make_config(bad)
    assert make_config({"agent": "a1", "buses": [{"id": "a", "transport": {"type": "mqtt"}}]}).stamp == "agent-a1"


def test_the_tools_are_six_and_the_refusals_closed():
    assert sorted(door_module.TOOLS) == ["describe", "emit", "list_apps", "list_buses", "observe", "subscribe"]
    assert door_module.REFUSALS == ("bad-argument", "unknown-bus", "not-attached", "unknown-app",
                                    "bus-refused", "too-large", "contested")
    for tool in agent_door.tool_schemas():
        props = tool["inputSchema"]["properties"]
        assert not {"src", "stamp", "caller", "source"} & set(props), tool["name"]


def _check_not_a_clock_master():
    """The door's bus is a client: it beats (contested needs the heartbeat) and puts no second
    publisher on `_bus/time` (composebus DEFAULT_PLUGINS)."""
    (hub,) = hubs("shop")
    agent = door("shop")
    bus = agent.attachments["shop"].bus
    mine = [m["ns"] for m in hub.log if m["src"] == bus.bus_id]
    assert "_bus/heartbeat" in mine, mine
    assert "_bus/time" not in mine, mine
    assert "time" not in bus.default_plugins
    agent.stop()


def test_the_door_is_not_a_second_clock_master():
    _check_not_a_clock_master()


# --------------------------------------------------------------------------------------- #
# The negative controls: each refusal's check, run with its refusal planted away, must FAIL.
# --------------------------------------------------------------------------------------- #
def _planted(code: str) -> dict[str, str]:
    return {**_sources(), "zz_planted.py": code}


CONTROLS = {
    "bad-argument": (_check_bus_scope, lambda mp: mp.setattr(door_module, "argument_rule", lambda n, a: "")),
    "unknown-bus": (_check_bus_scope, lambda mp: mp.setattr(Door, "_refuse", lambda s, c, t: {"ok": True})),
    "not-attached": (None, lambda mp: mp.setattr(
        "composeio.agent_door.attachment.BusAttachment.connected", property(lambda s: True))),
    "too-large": (lambda: _check_too_large(Limits(settle_s=0.0, emit_bytes=10 ** 9)), lambda mp: None),
    "bus-refused": (_check_bus_refused, lambda mp: mp.setattr(
        "composebus.namespace.Namespace.check_publish_access", lambda s, src: True)),
    "unknown-app": (_check_discover, lambda mp: mp.setattr(
        "composeio.agent_door.directory.Directory.live", lambda s, app: s.entries.get(app))),
    "contested": (lambda: _check_second_instance("i1"), lambda mp: None),
    "default-deny": (_check_filter, lambda mp: mp.setattr(
        "composeio.agent_door.filter.matches", lambda p, n: True)),
    "monitor-only": (_check_monitor_only, lambda mp: mp.setattr(
        Door, "_list_apps", lambda s, att, args: (att.publish_status(), {"ok": True})[1])),
    "stamp-scan": (lambda: _assert_empty(publish_sites(
        _planted("def f(bus):\n    bus.publish_state('x/y', 1, source='agent-a1')\n"))), lambda mp: None),
    "literal-scan": (lambda: _assert_empty(topic_literals(_planted("TOPIC = 'lamp/cmd/set_level'\n"))),
                     lambda mp: None),
    "session-scan": (lambda: _assert_empty(session_paths(_planted("import subprocess\n"))), lambda mp: None),
    "utf8-bytes": (_check_too_large_counts_utf8_bytes, lambda mp: mp.setattr(
        door_module, "json_bytes", lambda v: len(json.dumps(v, ensure_ascii=False)))),
    "page-bound-flag": (_check_page_bound_exceeded, lambda mp: mp.setattr(
        door_module, "page", lambda entries, limits: (*_page_unflagged(entries, limits), False))),
    "notice-stamp": (_check_notice_topic_is_the_stamp, lambda mp: _wrap_init(
        mp, Filter, lambda f: setattr(f, "audience", f.audience.removeprefix("agent-")))),
    "coalesced-reset": (_check_coalesced_resets, lambda mp: _wrap_init(
        mp, Filter, lambda f: setattr(f, "_pending", _StickyCounts()))),
    "describe-agent-callable": (_check_describe_agent_view, lambda mp: mp.setattr(
        directory_module, "_described", _without_agent_callable)),
    "clock-master": (_check_not_a_clock_master, lambda mp: mp.setattr(
        attachment_module, "CLIENT_PLUGINS", DEFAULT_PLUGINS)),
}


def _page_unflagged(entries, limits):
    """A page with the oversize entry alone that does not flag it (no page_bound_exceeded)."""
    shown, truncated, _flag = observer_page(entries, limits)
    return shown, truncated


def _wrap_init(mp, cls, after):
    real = cls.__init__

    def init(self, *a, **k):
        real(self, *a, **k)
        after(self)
    mp.setattr(cls, "__init__", init)


class _StickyCounts(dict):
    """Planted: a rate-drop count that is never reset when a notice goes out."""

    def pop(self, key, default=None):
        return self.get(key, default)


_real_described = directory_module._described


def _without_agent_callable(command, view):
    out = _real_described(command, view)
    out.pop("agent_callable", None)
    return out


def _assert_empty(found):
    assert found == []


@pytest.mark.parametrize("refusal", sorted(CONTROLS))
def test_negative_control(refusal, monkeypatch):
    run, plant = CONTROLS[refusal]
    plant(monkeypatch)
    with pytest.raises((Exception, Failed)):
        (run or (lambda: _check_not_attached(monkeypatch)))()


# --------------------------------------------------------------------------------------- #
# A real broker (mosquitto on localhost), and the door as an MCP server over stdio.
# --------------------------------------------------------------------------------------- #
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def broker(tmp_path):
    exe = shutil.which("mosquitto") or next((p for p in ("/opt/homebrew/sbin/mosquitto", "/usr/sbin/mosquitto")
                                              if os.path.exists(p)), None)
    if exe is None:
        pytest.skip("mosquitto is not installed")
    port = _free_port()
    conf = tmp_path / "m.conf"
    conf.write_text(f"listener {port} 127.0.0.1\nallow_anonymous true\n")
    proc = subprocess.Popen([exe, "-c", str(conf)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 0.1).close()
            break
        except OSError:
            time.sleep(0.05)
    yield port
    proc.terminate()
    proc.wait(10)


def _until(predicate, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = predicate()
        if got:
            return got
        time.sleep(0.05)
    return predicate()


def test_the_door_drives_an_app_over_a_real_broker(broker):
    pytest.importorskip("paho.mqtt")
    lamp = Lamp()
    lamp.connect_transport("mqtt", broker="127.0.0.1", port=broker)
    lamp.start()
    config = make_config({"agent": "a1", "instance": "i1", "buses": [
        {"id": "shop", "transport": {"type": "mqtt", "broker": "127.0.0.1", "port": broker}}]},
        Limits(settle_s=1.0))
    agent = Door(config)
    agent.start()
    try:
        assert _until(lambda: agent.attachments["shop"].directory.entries.get("lamp"))
        # A retained heartbeat is no evidence of a live node, so a door that attaches after the
        # app lists it from the app's next live beat: within one interval (5 s).
        listed = _until(lambda: ok(agent.call_tool("list_apps", {"bus": "shop"}))["apps"], timeout=12.0)
        assert [a["app"] for a in listed] == ["lamp"]
        line = ok(agent.call_tool("describe", {"bus": "shop", "app": "lamp"}))["commands"][0]["line"]
        assert line == "set_level(level:int[0..10]) — set the lamp level"
        ok(agent.call_tool("emit", {"bus": "shop", "topic": "lamp/cmd/set_level", "value": {"level": 4}}))
        assert _until(lambda: lamp.seen) == [("set_level", {"level": 4}, "agent-a1")]
    finally:
        agent.stop()
        lamp.stop()


def test_the_door_serves_its_tools_over_mcp_stdio(tmp_path):
    pytest.importorskip("mcp")
    conf = tmp_path / "door.yaml"
    conf.write_text("agent: a1\ninstance: i1\nbuses:\n  - id: shop\n    transport: {type: mqtt, broker: 127.0.0.1, port: 1}\n")
    proc = subprocess.Popen([sys.executable, "-m", "composeio.agent_door", "--config", str(conf)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)

    def ask(rid, method, params=None):
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}) + "\n")
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())

    try:
        init = ask(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "test", "version": "0"}})
        assert init["result"]["serverInfo"]["name"] == "composeio-agent-door"
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        names = sorted(t["name"] for t in ask(2, "tools/list")["result"]["tools"])
        assert names == sorted(door_module.TOOLS)
        result = ask(3, "tools/call", {"name": "emit", "arguments": {"bus": "shop", "topic": "x/y",
                                                                     "value": 1, "src": "x"}})
        assert json.loads(result["result"]["content"][0]["text"])["refusal"] == "bad-argument"
    finally:
        proc.stdin.close()
        proc.wait(20)


def test_filter_rules_refused_from_a_peer_are_ignored():
    f = Filter(FAST, None, None, "a1")
    assert f.load({"v": 1, "rules": [{"pattern": "a/#", "action": "queue"}]}) is True
    assert f.load({"v": 1, "rules": [{"pattern": "a/#", "action": "queue", "evil": 1}]}) is False
    assert f.load({"v": 2, "rules": []}) is False and f.rules == [{"pattern": "a/#", "action": "queue"}]
