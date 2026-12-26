"""Three names on composeio's public surface ([SPEC:CXC-INTENT-DELIVERY] [REQ-COMPOSEIO-APP-EXPORTS]).

An app such as the carousel declares a command with an argument (`ArgSpec`, `DictionaryError`) and
runs a guarded periodic tick (`park`) from `composeio` alone. Each exported name is the SAME object as
in its home module: an export, never a copy.
"""
from __future__ import annotations

import importlib


def test_scen_composeio_app_exports_identity():
    """SCEN-COMPOSEIO-APP-EXPORTS-IDENTITY: the three import from composeio, each `is` its home
    module's object and each is in `__all__`; control: a name the home module has but composeio does
    not export is not in `__all__`."""
    import composeio
    from composeio import ArgSpec, DictionaryError, park
    homes = {"ArgSpec": ("composeio.app_dictionary", ArgSpec),
             "DictionaryError": ("composeio.app_dictionary", DictionaryError),
             "park": ("composeio.source_bus", park)}
    for name, (home, obj) in homes.items():
        assert obj is getattr(importlib.import_module(home), name), f"{name} is not {home}.{name}"
        assert name in composeio.__all__, f"{name} is not in composeio.__all__"
    # control: membership is not vacuous
    from composeio.app_dictionary import CommandSpec  # noqa: F401  (importable from its home)
    assert "CommandSpec" not in composeio.__all__
    assert len(composeio.__all__) == len(set(composeio.__all__)), "a name is in __all__ twice"


def test_importing_composeio_does_not_import_source_bus():
    """`park` is resolved on first use, so `import composeio` imports neither composeio.source_bus
    nor composebus.tick (as before the export); control: `from composeio import park` does."""
    import subprocess
    import sys
    code = ("import sys, composeio; a = 'composeio.source_bus' in sys.modules or "
            "'composebus.tick' in sys.modules; from composeio import park; "
            "import composeio.source_bus as sb; print(a, park is sb.park)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.split() == ["False", "True"], out.stdout
