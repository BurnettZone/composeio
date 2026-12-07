"""What ``import compose_plugins.peers`` loads and does ([PEER-R-IMPORTS])."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from peers_helpers import peers

PACKAGE = Path(__file__).resolve().parents[1]
FOLDERS = [str(PACKAGE), str(PACKAGE.parent / "composebus")]

# Runs in a fresh process: only what the import itself adds is counted, so a module that
# the interpreter's own start loaded (a .pth file) isn't blamed on the package.
SCRIPT = """
import json, os, sys, threading
sys.path[:0] = sys.argv[1:]
modules, environ, threads = set(sys.modules), dict(os.environ), set(threading.enumerate())
import compose_plugins.peers
new = {name.partition(".")[0] for name in set(sys.modules) - modules}
print(json.dumps({
    "packages": sorted(name for name in new if name not in sys.stdlib_module_names
                       and not name.startswith("_sysconfigdata")),
    "threads": [str(one) for one in set(threading.enumerate()) - threads],
    "environ": dict(os.environ) == environ,
    "files": [sys.modules[name].__file__ for name in ("compose_plugins", "composebus")
              if name in sys.modules]}))
"""


def test_imports():
    done = subprocess.run([sys.executable, "-I", "-c", SCRIPT, *FOLDERS],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    found = json.loads(done.stdout)
    assert set(found["packages"]) <= {"compose_plugins", "composebus"}
    assert found["threads"] == []
    assert found["environ"] is True
    assert all(name.startswith(tuple(FOLDERS)) for name in found["files"])


def test_imports_the_package_is_listed_for_the_wheel():
    peers()
    text = (PACKAGE / "pyproject.toml").read_text(encoding="utf-8")
    listed = re.search(r"^packages\s*=\s*\[(.*?)\]", text, re.DOTALL | re.MULTILINE)
    assert listed and '"compose_plugins.peers"' in listed.group(1)
