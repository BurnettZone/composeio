"""The composebus that composeio pins has every kernel call composeio makes, and honours the delivery
marks its MQTT transport sets ([SPEC:CXC-INTENT-DELIVERY]; RISK-INTENT-DELIVERY-KERNEL-RELEASE).

`test_composebus_pin_matches_tree` makes the pin and python/composebus's version one fact. It cannot
see that python/composebus holds a call the PUBLISHED release of that version lacks: the tree said
0.1.6 while it held `subscribe_receipts`, and PyPI's 0.1.6 has no such method, so
`pip install composeio` beside it fails on the first carousel. This test asks the pinned composebus
itself, in a child interpreter (`-I`: no PYTHONPATH, no working folder), for every name in
`composeio.kernel_calls.KERNEL_CALLS`.

WHICH composebus. By default, with no variable set, the one this environment imports: a child
interpreter run with `-I` (no PYTHONPATH, no working folder) imports composebus as an installed
composeio would (an installed one wins over the source tree, `composeio._seat_composebus`). Not this
process's: tests/conftest.py puts the tree's own composebus first, on purpose, so this process can
only ever see the tree's. The one imported must be the version python/pyproject.toml pins and have
every call, so a default run in an environment that holds PyPI's 0.1.6 wheel fails.
`COMPOSEIO_PINNED_COMPOSEBUS=<the folder holding composebus/>` is only an override, for checking a
release unpacked from its wheel (never installed) without putting it on the path.

THE DELIVERY MARKS (`composeio.kernel_calls.KERNEL_MARKS`). The MQTT transport marks each copy it
routes by subscription identifier (`BusMessage.delivered_for`, `for_bus`); a composebus that ignores
the marks hands a publish to each of two overlapping patterns twice (PyPI's 0.1.6 does). The probe
hands that composebus's bus the two copies the broker sends for one publish over `fam/*` and `*`, and
each pattern subscriber and the monitor must be called once.

Negative controls run every time: a composebus without the call is reported, and so is the tree's own
composebus with the marks planted out of its bus, so a probe that silently finds nothing cannot pass.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from composeio.kernel_calls import KERNEL_CALLS, KERNEL_MARKS

from .test_composebus_pin_matches_tree import DEPENDENTS, composebus_pins

ENV = "COMPOSEIO_PINNED_COMPOSEBUS"
PYTHON_DIR = Path(__file__).resolve().parents[1]

PROBE = """\
import json, sys
if sys.argv[1]:
    sys.path.insert(0, sys.argv[1])
import composebus, composebus.bus
names, marks = json.loads(sys.argv[2]), json.loads(sys.argv[3])

def routed():
    # One publish over `fam/*` and `*`, as the MQTT transport hands it over: two copies, each marked.
    from composebus.transport import BusMessage, MessageType
    from composebus.transport_local import LocalTransport
    fields = getattr(BusMessage, "__dataclass_fields__", {})
    link, got = LocalTransport(), {"fam/*": 0, "*": 0, "monitor": 0}
    bus = composebus.bus.ComposeIOBus("probe", global_transport=link)
    for p in ("fam/*", "*"):
        bus.subscribe_pattern(p, lambda n, v, o=None, p=p: got.__setitem__(p, got[p] + (n == "fam/x")))
    bus.on_message(lambda m: got.__setitem__("monitor", got["monitor"] + (m.namespace == "fam/x")))
    bus.start(announce_time=False)
    for pattern, own in (("fam/*", True), ("*", False)):
        m = BusMessage(namespace="fam/x", type=MessageType.STATE, value=1, source="far",
                       scope="global", sequence=1)
        m.delivered_for, m.for_bus = frozenset({pattern}), own
        link.send(m)
    bus.stop()
    return [n for n in marks if n not in fields], got

try:
    marks_missing, routing = routed()
    error = None
except Exception as e:
    marks_missing, routing, error = sorted(marks), None, f"{type(e).__name__}: {e}"
print(json.dumps({"file": composebus.__file__, "version": getattr(composebus, "__version__", None),
                  "missing": [n for n in names if not hasattr(composebus.bus.ComposeIOBus, n)],
                  "marks_missing": marks_missing, "routing": routing, "routing_error": error}))
"""

#: what each subscriber of the probe must get from the two copies of one publish
ROUTED = {"fam/*": 1, "*": 1, "monitor": 1}


def probe(location: "Path | None", names) -> dict:
    """Import composebus in a child interpreter (`-I`), from `location` when one is given, else as
    the environment resolves it; its file, version and missing names."""
    r = subprocess.run([sys.executable, "-I", "-B", "-c", PROBE, str(location or ""),
                        json.dumps(sorted(names)), json.dumps(sorted(KERNEL_MARKS))],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, f"the probe failed at {location or 'the environment'}:\n{r.stderr[-2000:]}"
    out = json.loads(r.stdout.strip().splitlines()[-1])
    if location is not None:
        imported = Path(out["file"]).resolve()
        assert imported.is_relative_to(location.resolve()), \
            f"the probe imported {imported}, not the composebus at {location}"
    return out


def pinned_composebus() -> "tuple[Path | None, str, str]":
    """(where the composebus to check is, None for the environment's own; how that was decided; the
    version composeio pins)."""
    pins = composebus_pins(DEPENDENTS["composeio"].read_text(encoding="utf-8"))
    assert len(pins) == 1, f"composeio has {len(pins)} composebus pins: {pins}"
    op, version = pins[0]
    assert op == "==", f"composeio pins composebus{op}{version}, not one exact release"
    override = os.environ.get(ENV)
    if override:
        return Path(override), f"{ENV}={override}", version
    return None, "the composebus this environment imports (python -I)", version


def problems_of(out: dict, version: str, how: str) -> list:
    """Everything wrong with the composebus a probe reported, each as one sentence."""
    found = []
    if out["version"] != version:
        found.append(f"{how}: that composebus is {out['version']}, composeio pins {version}")
    need = {name: KERNEL_CALLS[name] for name in out["missing"]}
    if need:
        found.append(f"composeio pins composebus=={version}, and that composebus ({how}, {out['file']}) "
                     f"has no ComposeIOBus.{', .'.join(need)}; release composebus with it (needs {need}) "
                     f"and move the pin")
    if out["marks_missing"] or out["routing"] != ROUTED:
        found.append(f"that composebus ({out['file']}) does not honour the delivery marks "
                     f"{sorted(KERNEL_MARKS)} (needs {sorted(set(KERNEL_MARKS.values()))}): fields "
                     f"missing {out['marks_missing']}, one publish over two overlapping patterns gave "
                     f"{out['routing']} (owed {ROUTED}){'; ' + out['routing_error'] if out['routing_error'] else ''}")
    return found


def test_the_pinned_composebus_has_every_kernel_call():
    location, how, version = pinned_composebus()
    problems = problems_of(probe(location, KERNEL_CALLS), version, how)
    assert not problems, "\n".join(problems)


def test_negative_control_a_composebus_without_the_call_is_reported(tmp_path):
    fake = tmp_path / "composebus"
    fake.mkdir()
    (fake / "__init__.py").write_text('__version__ = "0.0.0"\n')
    (fake / "bus.py").write_text("class ComposeIOBus:\n    def subscribe(self, n, cb):\n        pass\n")
    out = probe(tmp_path, KERNEL_CALLS)
    assert out["version"] == "0.0.0" and out["missing"] == sorted(KERNEL_CALLS)
    assert out["routing"] is None and problems_of(out, "0.0.0", "fake")


def test_negative_control_a_composebus_that_ignores_the_delivery_marks_is_reported(tmp_path):
    """The tree's own composebus with its bus planted to ignore both marks, as 0.1.6's does."""
    import shutil
    shutil.copytree(PYTHON_DIR / "composebus" / "composebus", tmp_path / "composebus",
                    ignore=shutil.ignore_patterns("__pycache__"))
    bus_py = tmp_path / "composebus" / "bus.py"
    text = bus_py.read_text(encoding="utf-8")
    reads = ('getattr(msg, "for_bus", True)', 'getattr(msg, "delivered_for", None)')
    assert all(read in text for read in reads), \
        "premise: the marks are no longer read where this control plants them out"
    planted = text.replace(reads[0], "True").replace(reads[1], "None")
    bus_py.write_text(planted, encoding="utf-8")
    out = probe(tmp_path, KERNEL_CALLS)
    assert out["missing"] == [] and out["marks_missing"] == [], out
    assert out["routing"] == {"fam/*": 2, "*": 2, "monitor": 2}, out
    assert any("delivery marks" in p for p in problems_of(out, out["version"], "planted"))
    control = probe(PYTHON_DIR / "composebus", KERNEL_CALLS)
    assert control["routing"] == ROUTED, f"control: the tree's own composebus gave {control}"


def test_every_kernel_call_site_names_a_row_of_the_table():
    """A `kernel_call(bus, "<name>")` whose name is missing from KERNEL_CALLS would escape the pinned
    check above, so every call site in composeio must name a row (and there is at least one)."""
    sites = set()
    for path in (PYTHON_DIR / "composeio").rglob("*.py"):
        sites |= set(re.findall(r'kernel_call\([^,()]+,\s*"(\w+)"\)', path.read_text(encoding="utf-8")))
    assert "subscribe_receipts" in sites, sites
    assert sites <= set(KERNEL_CALLS), f"kernel calls with no row in KERNEL_CALLS: {sites - set(KERNEL_CALLS)}"
