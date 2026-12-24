"""composeio's declared compose-plugins pins must equal the in-tree compose-plugins version.

python/pyproject.toml pins compose-plugins twice, in the ``plugins`` extra and in
``all``. The test suite imports compose_plugins from the tree, so a stale pin
would pass every other test while an install from an index resolved the old
release.

Both sides are read from the pyproject files, never from an installed
distribution. The reader is given a negative control, so a reader that silently
finds nothing cannot pass the main check.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = pytest.importorskip("tomli")

PYTHON_DIR = Path(__file__).resolve().parents[1]
PLUGINS_PYPROJECT = PYTHON_DIR / "compose_plugins" / "pyproject.toml"
COMPOSEIO_PYPROJECT = PYTHON_DIR / "pyproject.toml"

# The extras of composeio that must each carry the pin.
EXTRAS = ("plugins", "all")

_NAME = re.compile(r"^\s*compose[-_.]plugins(?![-_.A-Za-z0-9])", re.IGNORECASE)


def pin_problem(text: str, extra: str, version: str) -> str | None:
    """None when the extra pins exactly compose-plugins==<version>, else the reason."""
    deps = tomllib.loads(text)["project"].get("optional-dependencies", {}).get(extra, [])
    found = [d for d in deps if _NAME.match(d)]
    if len(found) != 1:
        return f"expected exactly one compose-plugins entry, found {len(found)}: {found}"
    spec = _NAME.sub("", found[0]).replace(" ", "")
    if spec != f"=={version}":
        return f"declares {found[0]!r}, in-tree python/compose_plugins is {version}"
    return None


@pytest.mark.parametrize("extra", EXTRAS)
def test_compose_plugins_pin_matches_in_tree_version(extra):
    version = tomllib.loads(PLUGINS_PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]
    problem = pin_problem(COMPOSEIO_PYPROJECT.read_text(encoding="utf-8"), extra, version)
    assert problem is None, f"extra {extra!r} of python/pyproject.toml: {problem}"


@pytest.mark.parametrize("deps, expect_ok", [
    (["pyyaml>=6.0", "compose-plugins==0.6.1"], True),
    (["compose-plugins==0.6.0"], False),        # a stale pin
    (["compose-plugins>=0.6.1"], False),        # a floor is not a pin
    (["compose-plugins"], False),               # unpinned
    (["pyyaml>=6.0"], False),                   # missing entirely
    (["compose-plugins-extra==0.6.1"], False),  # a different distribution
    (["compose-plugins==0.6.1", "compose-plugins==0.6.1"], False),
])
def test_negative_control_reader_detects_drift(deps, expect_ok):
    body = ", ".join(f'"{d}"' for d in deps)
    text = f'[project]\nname = "x"\n[project.optional-dependencies]\nplugins = [{body}]\n'
    assert (pin_problem(text, "plugins", "0.6.1") is None) is expect_ok
