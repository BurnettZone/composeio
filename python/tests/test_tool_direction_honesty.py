"""A tool declared `read` MUST NOT change anything ([CXC-MCP-TOOL-DECLARATION], `command-direction`).

Every `McpToolDecl` in the tree is found twice (in the source and on the imported plug-in classes), and
every `read` tool is CALLED through the real MCP peer against seeded state. The call fails the check if
it changes a file or the plug-in's state, or puts anything on the bus besides its query and the answer.
A `read` tool with no probe fails too, so a new tool cannot pass by not being looked at.

The controls plant a destructive `read` and an honest one, and redeclare the real delete tool as `read`.

Not seen by this check: state a probe does not snapshot, and effects on hardware behind a fake.
"""
from __future__ import annotations

import ast
import base64
import importlib
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import pytest
from pydantic import BaseModel

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO / "services") not in sys.path:
    sys.path.insert(0, str(_REPO / "services"))

from composeio.composeserver import ComposeServer  # noqa: E402
from composeio.plugin import (  # noqa: E402
    ComposePlugin, McpToolDecl, NamespaceMapping, ReadMode, ToolDirection,
)
from composeio.transport_mcp import MCPConnector  # noqa: E402
from composeio.plugins.bus_storage import BusStoragePlugin  # noqa: E402
from composeio.plugins.fingerprint_manager import FingerprintManagerPlugin  # noqa: E402
from composeio.plugins.fingerprint_template_store import FingerprintTemplateStorePlugin  # noqa: E402
from print_services.plugin import PrintServicesPlugin  # noqa: E402
from storage_monitor.plugin import StorageMonitorPlugin  # noqa: E402
from time_service.plugin import TimeBasePublisherPlugin  # noqa: E402

TENANT = "probe"
# DEFECT-DESTRUCTIVE-MCP-TOOL-DECLARED-TOOLDIRECTION-CEEBBD. The fix removes this and both marks.
KNOWN_MISMATCH = "fingerprint_template_store.delete_fingerprint_template_by_id"
_KNOWN = pytest.mark.xfail(strict=True, raises=AssertionError,
                           reason=f"{KNOWN_MISMATCH} deletes and is declared read")
_SKIPPED_DIRS = {"tests", "node_modules", ".git", "build", "dist", ".venv", "venv"}


# -- discovery ------------------------------------------------------------- #
def _sources() -> "list[Path]":
    return [p for p in _REPO.rglob("*.py")
            if not _SKIPPED_DIRS.intersection(p.relative_to(_REPO).parts)]


def _declared_in_source() -> "dict[tuple[str, str], str]":
    """(file, tool name) -> declared direction, read from the syntax tree."""
    found: dict = {}
    for path in _sources():
        text = path.read_text(encoding="utf-8", errors="replace")
        if "McpToolDecl(" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "McpToolDecl":
                kw = {k.arg: k.value for k in node.keywords}
                found[(str(path.relative_to(_REPO)), kw["name"].value)] = kw["direction"].attr
    return found


def _module_name(rel: str) -> str:
    parts = Path(rel).with_suffix("").parts
    return ".".join(parts[1:])  # drop the leading `python/` or `services/`


def _plugin_classes(rel: str) -> "list[type[ComposePlugin]]":
    module = importlib.import_module(_module_name(rel))
    return [c for c in vars(module).values()
            if isinstance(c, type) and issubclass(c, ComposePlugin)
            and c.__module__ == module.__name__ and c.mcp_tools]


def _registered() -> "dict[str, tuple[str, McpToolDecl]]":
    """exposed name -> (file, declaration), read from the imported classes."""
    out: dict = {}
    for rel in sorted({f for f, _ in _declared_in_source()}):
        for cls in _plugin_classes(rel):
            for tool in cls.mcp_tools:
                out[tool.exposed_name(cls.name)] = (rel, tool)
    return out


REGISTERED = _registered()
READ_TOOLS = sorted(n for n, (_, t) in REGISTERED.items() if t.direction is ToolDirection.READ)


# -- probes ---------------------------------------------------------------- #
@dataclass
class Probe:
    """How to call one tool so that a change, if the tool makes one, has something to change."""
    build: "Callable[[Path], ComposePlugin]"
    args: dict
    hit: "Callable[[dict], bool]"
    seed: "Callable[[Any, ComposePlugin], None]" = lambda bus, plugin: None
    state: "Callable[[ComposePlugin], Any]" = lambda plugin: None


def _answered(result: dict) -> bool:
    return bool(result.get("ok")) and result.get("result", {}).get("ok", True)


def _template_store(cls=FingerprintTemplateStorePlugin):
    return lambda tmp: cls(config={"data_dir": str(tmp), "http_enabled": False})


def _seed_template(bus, plugin) -> None:
    plugin.store.put("seeded", b"template-bytes")


def _template_probe(args: dict, cls=FingerprintTemplateStorePlugin) -> Probe:
    return Probe(_template_store(cls), args, _answered, seed=_seed_template)


def _bus_storage(tmp):
    return BusStoragePlugin(config={"data_dir": str(tmp)})


def _seed_config(bus, plugin) -> None:
    bus.publish_state(
        "bus_storage/config/store/request",
        {"target_namespace_id": "seeded", "config_metadata_json": None,
         "config_payload_base64": base64.b64encode(b"cfg").decode()}, source="seeder")


def _manager(tmp):
    return FingerprintManagerPlugin({"devices": ["dev/probe"]},
                                    template_store_put=lambda *a: "x",
                                    template_resolver=lambda *a: b"")


def _seed_ready(bus, plugin) -> None:
    plugin._record_ready("dev/probe", {"n": 1})


def _manager_state(plugin):
    svc = plugin._service
    return (len(svc.store.persons), len(svc.store.templates),
            sorted(svc.reconcile_pending()), list(plugin._recent_ready))


class _Backend:
    id = "fake"
    descriptor = {"id": "fake", "kind": "test", "content_types": ["text"]}

    def status(self) -> dict:
        return {"state": "ready"}

    def submit(self, job: dict, page_cap=None) -> dict:
        return {"job_id": job.get("job_id"), "status": "done"}


def _printer(tmp):
    return PrintServicesPlugin(config={"heartbeat_seconds": 3600}, backends={"fake": _Backend()})


def _seed_job(bus, plugin) -> None:
    bus.publish_state("print_services/submit",
                      {"backend_name": "fake", "job_id": "seeded"}, source="seeder")


def _history(plugin):
    return [dict(e) for e in plugin._service._history]


def _present(result: dict) -> bool:
    return bool(result.get("ok")) and result.get("present") is True


PROBES = {
    "fingerprint_template_store.list_enrolled_fingerprint_template_ids": _template_probe({}),
    "fingerprint_template_store.get_fingerprint_template_by_id":
        _template_probe({"fingerprint_template_id": "seeded"}),
    "fingerprint_template_store.delete_fingerprint_template_by_id":
        _template_probe({"fingerprint_template_id": "seeded"}),
    "bus_storage.get_stored_config_for_namespace": Probe(
        _bus_storage, {"target_namespace_id": "seeded"}, _answered, seed=_seed_config),
    "bus_storage.list_all_stored_config_namespaces": Probe(
        _bus_storage, {}, _answered, seed=_seed_config),
    "fingerprint_manager.get_fingerprint_enrollment_status_for_device": Probe(
        _manager, {"device_id": "dev/probe"}, _answered, seed=_seed_ready, state=_manager_state),
    "fingerprint_manager.list_recent_fingerprint_ready_events": Probe(
        _manager, {}, _answered, seed=_seed_ready, state=_manager_state),
    "print_services.list_available_print_backends": Probe(
        _printer, {}, _present, state=_history),
    "print_services.get_print_job_status_by_id": Probe(
        _printer, {"job_id": "seeded"}, _answered, seed=_seed_job, state=_history),
    "storage_monitor.get_current_free_bytes_on_monitored_filesystem": Probe(
        lambda tmp: StorageMonitorPlugin(config={"interval_s": 3600}, measure=lambda _p: 1),
        {}, _present),
    "time_base_publisher.get_current_bus_time_base_epoch_seconds": Probe(
        lambda tmp: TimeBasePublisherPlugin(config={"tick_hz": 0.0001}), {}, _present),
}


# -- the instrument -------------------------------------------------------- #
def _files(root: Path) -> dict:
    return {str(p.relative_to(root)): (p.read_bytes() if p.is_file() else None)
            for p in root.rglob("*")}


def _expected_traffic(namespace: str, tool: McpToolDecl) -> bool:
    queries = tool.namespace_mapping.subscribes
    if namespace in queries:
        return tool.read_mode is ReadMode.QUERY
    roots = [q[:-len("/query")] for q in queries if q.endswith("/query")]
    return any(namespace.startswith(f"{r}/result/") for r in roots)


def effects_of(exposed: str, tool: McpToolDecl, probe: Probe, data: Path) -> "list[str]":
    """Call one tool once and return what changed. Empty means nothing did."""
    server = ComposeServer()
    plugin = probe.build(data)
    server.add_tenant(TENANT, plugins=[plugin], start=True)
    try:
        bus = server.tenant_bus(TENANT)
        probe.seed(bus, plugin)
        peer = MCPConnector(registry=server).new_peer()
        peer.select_tenant(TENANT)
        files, state, traffic = _files(data), probe.state(plugin), []
        bus.on_message(lambda msg: traffic.append(msg.namespace))
        result = peer.invoke(exposed, probe.args)
        assert probe.hit(result), f"the probe did not reach {exposed}: {result}"
        effects = [f"published on {n}" for n in traffic
                   if not n.startswith("_server/") and not _expected_traffic(n, tool)]
        after = _files(data)
        effects += [f"changed file {f}" for f in sorted(set(files) | set(after))
                    if files.get(f, b"<absent>") != after.get(f, b"<absent>")]
        if probe.state(plugin) != state:
            effects.append("changed plug-in state")
        return effects
    finally:
        server.stop()


# -- the checks ------------------------------------------------------------ #
def test_every_declaration_in_the_source_is_a_registered_tool():
    in_source = set(_declared_in_source())
    imported = {(rel, t.name) for rel, t in REGISTERED.values()}
    assert in_source and in_source == imported


def test_every_read_tool_has_a_probe():
    assert READ_TOOLS
    assert [n for n in READ_TOOLS if n not in PROBES] == []


@pytest.mark.parametrize(
    "exposed", [pytest.param(n, marks=_KNOWN) if n == KNOWN_MISMATCH else n for n in READ_TOOLS])
def test_a_read_tool_changes_nothing(exposed, tmp_path):
    assert exposed in PROBES, f"no probe for read tool {exposed}"
    rel, tool = REGISTERED[exposed]
    effects = effects_of(exposed, tool, PROBES[exposed], tmp_path)
    assert effects == [], f"{exposed} ({rel}) is declared read and {effects}"


# -- planted controls ------------------------------------------------------ #
class _NoArgs(BaseModel):
    pass


def _planted_tool(name: str) -> McpToolDecl:
    return McpToolDecl(
        name=name, input_model=_NoArgs, direction=ToolDirection.READ, read_mode=ReadMode.QUERY,
        namespace_mapping=NamespaceMapping(subscribes=[f"planted/{name}/query"]))


class _Planted(ComposePlugin):
    name = "planted"
    mcp_tools = [_planted_tool("peek"), _planted_tool("tidy"), _planted_tool("poke")]

    def __init__(self, data_dir: Path):
        super().__init__()
        self._record = data_dir / "record"

    def start(self, bus) -> None:
        self._bus = bus
        self._record.write_bytes(b"kept")
        bus.on_message(self._answer)

    def _answer(self, msg) -> None:
        if not (msg.namespace.startswith("planted/") and msg.namespace.endswith("/query")):
            return
        op = msg.namespace.split("/")[1]
        if op == "tidy":
            self._record.unlink()
        if op == "poke":
            self._bus.publish_event("relay/cmd/set", "set", data={"on": True}, source=self.name)
        self._bus.publish_event(f"planted/{op}/result/{msg.source}", "result",
                                data={"request_id": msg.data["request_id"], "ok": True},
                                source=self.name)


@pytest.mark.parametrize("name,expected", [
    ("peek", []),
    ("tidy", ["changed file record"]),
    ("poke", ["published on relay/cmd/set"]),
])
def test_control_the_check_tells_a_destructive_read_from_an_honest_one(name, expected, tmp_path):
    tool = next(t for t in _Planted.mcp_tools if t.name == name)
    probe = Probe(_Planted, {}, _answered)
    assert effects_of(f"planted.{name}", tool, probe, tmp_path) == expected


def test_control_the_real_delete_redeclared_read_is_caught(tmp_path):
    local = "delete_fingerprint_template_by_id"
    tools = [t.model_copy(update={"direction": ToolDirection.READ}) if t.name == local else t
             for t in FingerprintTemplateStorePlugin.mcp_tools]
    mislabelled = type("_Mislabelled", (FingerprintTemplateStorePlugin,), {"mcp_tools": tools})
    tool = next(t for t in tools if t.name == local)
    probe = _template_probe({"fingerprint_template_id": "seeded"}, cls=mislabelled)
    effects = effects_of(f"fingerprint_template_store.{local}", tool, probe, tmp_path)
    assert effects == ["changed file seeded.tmpl"]


@_KNOWN
def test_delete_template_is_declared_command():
    """[CXC-MCP-TOOL-DECLARATION] `command-direction` names this tool."""
    _, tool = REGISTERED["fingerprint_template_store.delete_fingerprint_template_by_id"]
    assert tool.direction is ToolDirection.COMMAND
