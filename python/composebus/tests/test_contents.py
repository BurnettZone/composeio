"""[CXC-CBK-PKG-CONTENTS] — the package holds exactly the 15 named top-level
modules (+ ``__init__.py``), the 6 ``plugins/`` files and the 9 ``peer/`` files
(composebus 0.1.6: ``tick.py``, REQ-PEER-TICK-HELPER, and the peer transport,
REQ-PEER-MODULE-HOME, with its copy of the decision where a listener binds; the release
after 0.1.6: ``media.py``, the media lane of spec 108), the 10 ``rules/`` files (the
state-profile rule library, SPEC:BUS-RULE-GRAMMAR DEC-SPE-LIBRARY-HOME), and nothing else.

Lists the .py files of the package as imported (the INSTALLED copy in a consumer
venv). Run directly to print the raw listing; exit 0 iff the sets match.
"""
from __future__ import annotations

import pathlib
import sys

TOP_LEVEL = {
    "bus.py", "bus_clock.py", "bus_envelope.py", "freshness.py", "module.py",
    "namespace.py", "selector.py", "state_engine.py", "transport.py",
    "transport_contract.py", "transport_local.py", "plugin.py", "transforms.py",
    "tick.py", "media.py",
}
PLUGINS = {
    "plugins/__init__.py", "plugins/state_manager.py", "plugins/discovery.py",
    "plugins/time.py", "plugins/liveness.py", "plugins/log.py",
}
PEER = {
    "peer/__init__.py", "peer/buffer.py", "peer/critical.py", "peer/frame.py",
    "peer/hub.py", "peer/link.py", "peer/listen_policy.py", "peer/mirror.py",
    "peer/provenance.py",
}
RULES = {
    "rules/__init__.py", "rules/_base.py", "rules/_document.py", "rules/_kinds.py", "rules/_logic.py",
    "rules/_machine.py", "rules/_profile.py", "rules/_tick.py", "rules/_timetable.py", "rules/_yaml.py",
}
EXPECTED = TOP_LEVEL | PLUGINS | PEER | RULES | {"__init__.py"}


def listing() -> tuple[pathlib.Path, set[str]]:
    import composebus
    pkg = pathlib.Path(composebus.__file__).resolve().parent
    return pkg, {p.relative_to(pkg).as_posix() for p in pkg.rglob("*.py")}


def test_package_contents_are_exactly_the_named_modules():
    assert len(TOP_LEVEL) == 15 and len(PLUGINS) == 6 and len(PEER) == 9 and len(RULES) == 10
    _, found = listing()
    assert found, "listed ZERO files — the instrument is blind"
    assert found == EXPECTED, {"missing": sorted(EXPECTED - found),
                               "unexpected": sorted(found - EXPECTED)}


def test_non_moving_plugins_are_not_importable_from_composebus():
    import importlib
    import pytest
    for name in ("bus_storage", "fingerprint_manager", "fingerprint_template_store"):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(f"composebus.plugins.{name}")


def main() -> int:
    pkg, found = listing()
    print(f"package_dir: {pkg}")
    print(f"files_found: {len(found)}")
    for f in sorted(found):
        print(f"  {f}")
    print(f"missing: {sorted(EXPECTED - found)}")
    print(f"unexpected: {sorted(found - EXPECTED)}")
    ok = found == EXPECTED
    print("RESULT: " + ("MATCH" if ok else "MISMATCH"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
