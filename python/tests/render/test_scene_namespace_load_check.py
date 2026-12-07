"""A scene namespace with a '*' anywhere but a trailing '/*' (or the whole name '*') fails at LOAD
([CXC-PS-NO-SILENT-SUBSCRIBE]), naming the scene file and the name, not later during widget wiring."""
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
PY_ROOT = os.path.abspath(os.path.join(HERE, os.pardir, os.pardir))
if PY_ROOT not in sys.path:
    sys.path.insert(0, PY_ROOT)

from composeio.render.engine.parser import (check_scene_namespaces, parse_compose_yaml,  # noqa: E402
                                                 parse_widget_tree)  # noqa: E402

BAD = ["a/*/b", "*/x", "a*", "a/*/b/*", "*/*"]
GOOD = ["a/b", "a/*", "*"]


def _scene(ns):
    return (f"widgets:\n  - {{type: Label, id: l1, text: x, namespace: '{ns}'}}\n")


@pytest.mark.parametrize("ns", BAD)
def test_bad_star_fails_at_load_naming_file_and_name(tmp_path, ns):
    p = tmp_path / "bad.compose.yaml"
    p.write_text(_scene(ns))
    with pytest.raises(ValueError) as ei:
        parse_compose_yaml(str(p))
    assert str(p) in str(ei.value)
    assert repr(ns) in str(ei.value)


@pytest.mark.parametrize("ns", GOOD)
def test_sanctioned_names_still_load(tmp_path, ns):
    p = tmp_path / "ok.compose.yaml"
    p.write_text(_scene(ns))
    parse_compose_yaml(str(p))


def test_bad_attr_binding_and_behavior_names_fail_at_load(tmp_path):
    p = tmp_path / "b.compose.yaml"
    p.write_text("widgets:\n  - {type: Label, id: l1, text: x, visible: {namespace: 'a/*/b'}}\n")
    with pytest.raises(ValueError, match=r"'a/\*/b'"):
        parse_compose_yaml(str(p))


def test_check_names_an_in_memory_scene_when_no_file():
    comp = parse_widget_tree({"widgets": [{"type": "Label", "id": "l", "text": "x", "namespace": "a*"}]})
    with pytest.raises(ValueError, match=r"<in-memory scene>.*'a\*'"):
        check_scene_namespaces(comp)
