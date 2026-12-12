"""Regression tests from an independent review: the move (REQ-PEER-MODULE-HOME). composebus
imports nothing from composeio, at run time or as a statement. The composeio side of the move
(REQ-PEER-REEXPORT-IN-COMPOSEIO) is checked in python/tests/bridge016_peer_qa."""

from __future__ import annotations

import ast
import os
import pathlib
import subprocess
import sys
import textwrap

#: python/composebus, the project whose package is checked.
BUS = str(pathlib.Path(__file__).resolve().parents[2])


def test_composebus_imports_nothing_from_composeio_at_runtime():
    """Every composebus module imported in a clean interpreter in which `import composeio`
    raises. Fails on a hard import AND on a soft (try/except) one, since sys.modules is read."""
    code = textwrap.dedent(f"""
        import sys, importlib, pkgutil
        sys.path[:0] = [{BUS!r}]
        class Block:
            def find_spec(self, name, path=None, target=None):
                if name == "composeio" or name.startswith("composeio."):
                    raise ImportError("composeio is blocked in this test")
                return None
        sys.meta_path.insert(0, Block())
        import composebus
        assert composebus.__file__.startswith({BUS!r}), composebus.__file__
        bad = []
        for info in pkgutil.walk_packages(composebus.__path__, "composebus."):
            if ".tests" in info.name:
                continue
            try:
                importlib.import_module(info.name)
            except ImportError as e:
                bad.append((info.name, str(e)))
        import composebus.peer as P
        for n in ("PeerHub", "PeerLink", "ActuationGuard", "CriticalAckOrigin",
                  "CriticalAcker", "Resolution", "MirrorIndex"):
            getattr(P, n)
        import composebus.tick as T
        T.guarded_tick, T.park, T.start_tick_thread
        leaked = sorted(m for m in sys.modules if m == "composeio" or m.startswith("composeio."))
        print("BAD", bad); print("LEAKED", leaked)
        assert not bad and not leaked
    """)
    r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def _composeio_imports(path):
    """(file, line, module) for each import statement of composeio in the module at `path`."""
    hits = []
    for node in ast.walk(ast.parse(open(path, encoding="utf-8").read())):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            continue
        hits += [(os.path.relpath(path, BUS), node.lineno, n) for n in names
                 if n == "composeio" or n.startswith("composeio.")]
    return hits


def test_no_composeio_import_statement_in_the_composebus_package():
    hits = []
    pkg = os.path.join(BUS, "composebus")
    for root, _d, files in os.walk(pkg):
        for f in files:
            if f.endswith(".py"):
                hits += _composeio_imports(os.path.join(root, f))
    assert hits == []
