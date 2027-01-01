"""Guard: no YAML fixture of the state-profile tests spells a key that the ESP32 boot YAML already uses.

One key has one meaning across every ComposeIO YAML document. This test passes
today and must keep passing: it is not xfail and it needs no library.

CPP_KEYS is every key the C++ readers of the boot YAML read (153 names, script-extracted from compose_scene.cpp,
freshness_yaml.cpp, gauge_bind.cpp and controller_config.cpp at composeio 7a68b56). ALLOWED is the keys both may spell:
namespace, emits, id and value, and those judged to mean the same in both (the KEEP rows of spec revisions 2.15 and
2.16). A name an author chooses (a bus name, a fact, a phase) and the author's data (a payload, an emit's value map) are
not grammar keys and are not checked.

A fixture is a module-level value: a string or a list of lines holding a document, or a mapping named *_SPEC. A document
written inside a function body is a failure, because this test could not see it.
"""

import ast
import importlib
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from _api import load_yaml  # noqa: E402

CPP_KEYS = frozenset("""
variables design widgets title background width w height h x y type id visible layer rotation scale namespace
behaviors default initial expr expression map when invert fill_color stroke_color color scrim_color stroke_width
corner_radius border children text font_size font_family font_weight weight align min_val min max_val max value unit
label warning_threshold danger_threshold style orientation reverse segments segment_colors segment_shape
segment_long_axis segment_gap padding min_segment_size state publish_namespace led_behavior src fps frames period_s
grid speed center_x center_y radius size body_size hud state_engine values on_value off_value target offset emits ns
tabs tab_label initial_tab tasks items name status nav_width nav_namespace sections messages voice sender from stamp
kind lines timestamp source show_heartbeats dismissible body panel_width panel_height decision_namespace
confirm_label confirm_value abort_label namespace_coordinates namespace_status max_digits placeholder max_len
clear_on_commit namespaces freshness quiet_by_construction refresh_interval timeout node freshness_classes members
channels hookup wires publishes to deadband ema step in_min in_max audio_cover uart tx_pin busy_pin baud subscribes
cues cue track relay_actuator pins states pin active_high dead_time_ms link_loss_off_s stored_speed_at_start
stored_speed_at_return retained_settle_ms
""".split())

ALLOWED = frozenset("namespace emits id value description in on rate_limit action kind scope source switch".split())

NAME_MAPS = frozenset(("derive", "modes", "overrides", "phases"))    # their keys are names the author chooses
MARK = "state_profile:"


def grammar_keys(node, parent=""):
    """Every grammar key of a loaded document or rule mapping, at any depth."""
    if isinstance(node, list):
        for item in node:
            yield from grammar_keys(item, parent)
    if not isinstance(node, dict):
        return
    for key, child in node.items():
        if parent not in NAME_MAPS and "/" not in str(key):
            yield str(key)
        is_data = key == "payload" or (key == "value" and parent == "emits")
        if not is_data:
            yield from grammar_keys(child, str(key))


def collisions(fixture):
    document = load_yaml(fixture) if isinstance(fixture, str) else fixture
    return sorted(set(grammar_keys(document)) & (CPP_KEYS - ALLOWED))


def _as_fixture(name, value):
    if name.endswith("_SPEC") and isinstance(value, dict):
        return value
    if isinstance(value, list) and value and all(isinstance(line, str) for line in value):
        value = "\n".join(value).replace("KEY", "on_unknown") + "\n"
    if isinstance(value, str) and MARK in value:
        return value
    return None


def fixtures_of(module):
    found = {f"{module.__name__}.{name}": _as_fixture(name, value) for name, value in vars(module).items()
             if not name.startswith("__")}
    return {name: fixture for name, fixture in found.items() if fixture is not None}


def hidden_documents(source):
    """The line numbers of document text that is neither a docstring nor part of a module-level assignment."""
    tree = ast.parse(source)
    seen = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            seen.add(id(node.value))
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            seen.update(id(part) for part in ast.walk(statement.value))
    return [node.lineno for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and MARK in node.value
            and id(node) not in seen]


# the planted control: old spellings the boot YAML reads, and the same words where they are the author's own data
_PLANTED = {"when": "== on", "default": "x"}
_PLANTED_TEXT = """
state_profile:
  id: planted
  version: 1
  derive:
    house/x:
      cases:
        - {when: {house/y: "== on"}, value: p}
      default: q
  emits:
    - {namespace: house/z, value: {state: {namespace: house/x, default: q}}, on: {house/x: {becomes: p}}}
"""


def test_no_fixture_key_collides_with_a_boot_yaml_key():
    assert len(CPP_KEYS) == 153
    sources = sorted(path for path in HERE.glob("*.py") if path != Path(__file__).resolve())
    fixtures = {}
    for path in sources:
        fixtures.update(fixtures_of(importlib.import_module(path.stem)))
        assert not hidden_documents(path.read_text()), (path.name, hidden_documents(path.read_text()))
    checked = {key for fixture in fixtures.values()
               for key in grammar_keys(load_yaml(fixture) if isinstance(fixture, str) else fixture)}
    assert {"derive", "cases", "if", "then", "otherwise", "moves", "timetable", "emits"} <= checked, sorted(checked)
    found = {name: collisions(fixture) for name, fixture in fixtures.items() if collisions(fixture)}
    assert not found, f"fixtures spell keys the boot YAML already uses: {found}"

    # the control: the check reports planted keys, and only those outside the author's data
    assert collisions(_PLANTED_TEXT) == ["default", "when"]
    assert collisions(_PLANTED) == ["default", "when"]
    assert hidden_documents("def f():\n    return 'state_profile:'\n") == [2]
