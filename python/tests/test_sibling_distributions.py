"""The tests of this tree run THIS tree's compose_plugins and composebus, not an installed copy.

conftest.py puts ``python/compose_plugins`` and ``python/composebus`` first on ``sys.path`` and on
``PYTHONPATH``. A host test file that expects the contract of this tree (0.6) is green against an
installed 0.6 only when that is the code under test: against an older installed package it is red,
or, if the expectation is read from the package, green for the wrong reason. These tests are the
control: they fail when an installed package is the one imported."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import compose_plugins
import composebus

TREE = Path(__file__).resolve().parents[1]               # <repo>/python


def inside(module, root: Path) -> bool:
    return Path(module.__file__).resolve().is_relative_to(root.resolve())


def test_compose_plugins_and_composebus_are_the_ones_of_this_tree():
    assert inside(compose_plugins, TREE / "compose_plugins"), compose_plugins.__file__
    assert inside(composebus, TREE / "composebus"), composebus.__file__


def test_the_tree_roots_are_first_on_the_path_and_on_pythonpath_for_the_children():
    installed = [n for n, one in enumerate(sys.path) if "site-packages" in one]
    for root in ("compose_plugins", "composebus"):
        assert str(TREE / root) in sys.path
        assert not installed or sys.path.index(str(TREE / root)) < min(installed), sys.path[:6]
    assert os.environ["PYTHONPATH"].split(os.pathsep)[:2] == [
        str(TREE / "compose_plugins"), str(TREE / "composebus")]


def test_a_child_process_imports_the_tree_too():
    out = subprocess.run(
        [sys.executable, "-c", "import compose_plugins, composebus; "
         "print(compose_plugins.__file__); print(composebus.__file__)"],
        capture_output=True, text=True, timeout=60, cwd=str(TREE.parent)).stdout.split()
    assert out and Path(out[0]).resolve().is_relative_to((TREE / "compose_plugins").resolve()), out
    assert Path(out[1]).resolve().is_relative_to((TREE / "composebus").resolve()), out


def test_the_version_under_test_is_the_one_the_tree_pins():
    text = (TREE / "compose_plugins" / "pyproject.toml").read_text()
    pinned = [line.split("=")[1].strip().strip('"') for line in text.splitlines()
              if line.startswith("version")][0]
    assert compose_plugins.__version__ == pinned, (compose_plugins.__version__, pinned)
