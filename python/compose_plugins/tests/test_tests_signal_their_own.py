"""No test of this package sends a signal to a process number that it read as text: when that
process is gone the number can belong to a stranger. A test that must end a process it did not
start takes it with ``psutil.Process`` while its parent still lives, and compares its start time
before it signals."""
from __future__ import annotations

import ast
from pathlib import Path

HERE = Path(__file__).resolve().parent
SIGNALS = {("os", "kill"), ("os", "killpg")}


def _is_signal(call: ast.Call) -> bool:
    f = call.func
    return isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and \
        (f.value.id, f.attr) in SIGNALS


def _reads_a_number(node: ast.AST) -> bool:
    """``int(...)`` anywhere in the expression: a number made from text."""
    return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "int"
               for n in ast.walk(node))


def offenders(source: str, name: str) -> "list[str]":
    found = []
    for node in ast.walk(ast.parse(source, name)):
        if isinstance(node, ast.Call) and _is_signal(node) and node.args and \
                _reads_a_number(node.args[0]):
            found.append(f"{name}:{node.lineno}")
    return found


def test_the_check_finds_the_pattern():
    """It can fail: a planted line is found, and one that signals its own child is not."""
    planted = "import os\nos.kill(int(pid), 9)\nos.killpg(int(text.strip()), 15)\n"
    assert offenders(planted, "planted") == ["planted:2", "planted:3"]
    assert offenders("import os\nos.kill(plugin.pid, 19)\n", "own") == []


#: older tests that still do it, each left for its owner to change; a new one fails here
OLDER = {"test_v05_ui_process.py"}


def test_no_test_signals_a_number_read_as_text():
    files = sorted(HERE.glob("*.py"))
    assert len(files) > 50, "the tests weren't found"
    found = [hit for f in files for hit in offenders(f.read_text(encoding="utf-8"), f.name)]
    assert [hit for hit in found if hit.split(":")[0] not in OLDER] == []
    assert {hit.split(":")[0] for hit in found} <= OLDER
