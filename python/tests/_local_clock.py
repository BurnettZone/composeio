"""One way for a fake-clock test to replace a module's `time.sleep` without touching the global one.

`install(monkeypatch, module, fn)` gives `module` a `time` whose `sleep` is `fn` and whose every other attribute is the
real `time`'s.  Patching `module.time.sleep` instead replaces the GLOBAL `time.sleep`, which every thread and the
standard library share (a `subprocess` wait loop, a helper thread): one stray call moves a fake clock a test reads for
an exact value, and the test fails only on a slower machine (PR 81).
"""
import time as _real


def install(monkeypatch, module, fn):
    class _Time:
        sleep = staticmethod(fn)

        def __getattr__(self, name):
            return getattr(_real, name)
    monkeypatch.setattr(module, "time", _Time())
