"""A subprocess a test starts imports THIS TREE's packages, not what is installed.

A test that starts a child process to prove the tree must not be answering for a stale
`composebus` or `compose_plugins` in site-packages: the conftest passes the tree's sibling
distribution roots down in PYTHONPATH, and a test that builds its own child environment extends
the inherited path rather than replacing it. Before this, the host smoke test replaced it, the
child imported an installed composebus without `declare_command`, and the test failed on the
tree for a reason that said nothing about the tree.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

PY = Path(__file__).resolve().parents[1]

_PROBE = ("import composebus, compose_plugins, composeio; "
          "print(composebus.__file__); print(compose_plugins.__file__); print(composeio.__file__)")


def _where(env):
    out = subprocess.run([sys.executable, "-c", _PROBE], env=env, capture_output=True, text=True,
                         timeout=60, cwd=str(PY.parent))
    assert out.returncode == 0, out.stderr
    return [Path(line).resolve() for line in out.stdout.split()]


def test_a_child_with_the_inherited_environment_imports_the_tree():
    kernel, plugins, product = _where(dict(os.environ))
    assert PY / "composebus" in kernel.parents, f"composebus came from {kernel}, not the tree"
    assert PY / "compose_plugins" in plugins.parents, f"compose_plugins came from {plugins}, not the tree"
    assert PY in product.parents


def test_a_child_whose_path_extends_the_inherited_one_imports_the_tree():
    """The shape the host smoke test uses: its own roots first, then what the conftest passed down."""
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(
        [str(PY), str(PY.parent / "services"), os.environ.get("PYTHONPATH", "")]))
    kernel, plugins, _product = _where(env)
    assert PY / "composebus" in kernel.parents, f"composebus came from {kernel}, not the tree"
    assert PY / "compose_plugins" in plugins.parents


def test_the_installed_distributions_are_what_a_replaced_path_would_have_found():
    """The control: with the path REPLACED (the old smoke-test shape) the child may import an
    installed distribution, which is exactly what the two tests above guard against. On a machine
    with nothing installed this control has nothing to show, and says so by skipping."""
    import importlib.util
    import pytest
    env = dict(os.environ, PYTHONPATH=str(PY))
    kernel, _plugins, _product = _where(env)
    if PY / "composebus" in kernel.parents:
        pytest.skip("no distribution of composebus is installed here: the control cannot differ")
    assert importlib.util.find_spec("composebus") is not None
