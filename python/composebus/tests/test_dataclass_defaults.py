"""No dataclass of composebus has a field default that a supported Python refuses. Python 3.11 and
later refuse a default whose type has no hash. The type of a read-only mapping has none before
Python 3.12, so on 3.11 `import composebus.bus` failed.
"""

import dataclasses
import importlib
import os
import pkgutil

os.environ["COMPOSEIO_OVERLAY_ENV"] = "none"

import composebus


def test_dataclass_defaults_are_hashable():
    """hash() is called on the value of each default, not on its type: an empty read-only mapping
    fails that on every Python, so the fault is seen on newer ones too."""
    bad = []
    for info in pkgutil.walk_packages(composebus.__path__, "composebus."):
        for cls in vars(importlib.import_module(info.name)).values():
            if not (isinstance(cls, type) and dataclasses.is_dataclass(cls)):
                continue
            for f in dataclasses.fields(cls):
                try:
                    hash(f.default)
                except TypeError:
                    bad.append(f"{cls.__module__}.{cls.__qualname__}.{f.name}")
    assert sorted(set(bad)) == []
