"""The conformance check a ComposeApp runs on its own command dictionary.

[SPEC:CXC-AGENT-DOOR] [REQ-DOOR-DICT-CONFORMANCE]. `check(app)` returns a list of findings
`{code, command, text}`; as a command line,

    python -m composeio.app_conformance <module>:<AppClass> [--out app-conformance.json]

prints the JSON report `{"app", "findings"}` (and writes it to `--out`), exiting 0 only when there
is no finding, 1 when there is one, 2 when the app can't be loaded.

It runs the SAME checks as `command()` and `start()` (composeio.app_dictionary and
`ComposeApp._dictionary_findings`), so the three cannot disagree. It fails only an app that
declares commands badly: an app with no command has no finding. `ask-without-host` is a finding
and never a start refusal, so no app is blocked in build step 1.

`check(app)` runs the app's setup() if start() has not (once; start() then skips it), so pass an
app that has not started, or one whose dictionary is already as you want it checked. It starts no
bus and publishes nothing.
"""
from __future__ import annotations

import argparse
import importlib
import json
import sys

from composeio.app_dictionary import DictionaryError, finding


def check(app) -> list[dict]:
    """Every finding of `app`'s dictionary: a declaration its setup() refused, then the rest."""
    found = []
    if app._config is None and not app._setup_done:
        app._setup_done = True
        try:
            app._run_setup()
        except DictionaryError as exc:
            found.append(finding(exc.code, exc.command, exc.text))
    return found + app._dictionary_findings()


def _load(target: str):
    module_name, _, class_name = target.partition(":")
    if not module_name or not class_name:
        raise ValueError(f"expected <module>:<AppClass>, got {target!r}")
    return getattr(importlib.import_module(module_name), class_name)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m composeio.app_conformance",
                                     description="Check a ComposeApp's command dictionary.")
    parser.add_argument("target", help="<module>:<AppClass>")
    parser.add_argument("--out", help="also write the JSON report here")
    opts = parser.parse_args(argv)
    try:
        app = _load(opts.target)()
    except Exception as exc:  # noqa: BLE001 - any failure to load is a usage error, said once
        print(f"app_conformance: cannot load {opts.target}: {exc}", file=sys.stderr)
        return 2
    report = {"app": app._app_id, "findings": check(app)}
    text = json.dumps(report, indent=2, ensure_ascii=False)
    print(text)
    if opts.out:
        with open(opts.out, "w", encoding="utf-8") as out:
            out.write(text + "\n")
    return 1 if report["findings"] else 0


if __name__ == "__main__":
    sys.exit(main())
