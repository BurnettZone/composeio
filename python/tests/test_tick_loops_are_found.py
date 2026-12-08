"""The next unguarded tick loop fails CI: two scans that FIND loops instead of listing them.

[CXC-SOB-TICK-SURVIVES] / [CXC-SOB-TICK-HEALTH]. ``test_tick_threads_survive.py`` drives the loops
we know of; a loop added later is not in its list. These scans read every non-test ``.py`` file in
the repository with ``ast`` and fail on:

The allow-lists are keyed on (file, QUALIFIED name: ``Class.method``, or ``outer.inner`` for a nested
function), so a new loop whose function merely shares a bare name with an allowed one is not covered.

(a) a ``park(..., on_tick=...)`` call that passes no ``name`` or no ``bus``: the tick is guarded
    by ``park`` itself, but the source would not say "failing"/"ok"/"stopped" as state.
(b) a thread target (``threading.Thread(target=...)``, or the ``run`` of a ``Thread`` subclass)
    whose body holds a ``while`` loop with no exception handling inside it, unless the target is
    on the short, reasoned allow-list below.

WHAT SCAN (b) CANNOT SEE (so a green run is not a proof):
  * a target it cannot resolve to a function in the SAME file (``obj.method`` of another object,
    a variable, ``functools.partial``, an executor, an ``asyncio`` task, a ``Timer``, a thread
    started by a library): counted and reported, never checked;
  * a loop that is not a ``while`` (``for`` over an endless iterator, recursion, a loop in a
    called helper): only loops written directly in the target's own body are read;
  * what a handler DOES: any ``except Exception`` / ``BaseException`` / bare ``except`` that does
    not itself ``raise``, ``return`` or ``break`` counts as handling, even ``pass`` (silent), and a
    ``try`` that only catches a narrow type (``OSError``) does not;
  * a guard is recognised by NAME: a local bound to ``guarded_tick(...)`` or ``survive_poll(...)`` in
    the target's own body and called in the loop counts as handling, whatever it wraps; a guard
    held on ``self`` or built elsewhere is not recognised;
  * a ``while`` loop whose protection is a ``try`` OUTSIDE the loop (one exception then ends the
    loop, which is the defect, so this IS flagged), or a guard applied by the caller;
  * code generated at run time and files outside the repository.

NOT SEEN, ON PURPOSE (found by review, planted in a copy, each stays green; no more coverage is
being built here, so this list is the honest statement of what a green run does not prove):
  * an alias of ``park`` (``from composeio.source_bus import park as hold``; ``p = source_bus.park``)
    and of ``Thread`` (``from threading import Thread as Th``): both scans match the NAME only;
  * a ``Thread`` given its target by POSITION (``Thread(None, fn)``): skipped, not even counted
    as unresolved; a ``Thread`` subclass whose base is a project class (``class W(Base)``,
    ``class W(other.StoppableThread)``): only a base literally named ``Thread`` counts;
  * a ``try`` that wraps only the sleep or wait (``while True: work(); try: sleep() except
    Exception: pass``): any ``try`` with a keep-going handler inside the loop counts as handling,
    whatever it wraps; a handler that ends the loop under an ``if`` (``except Exception: if x:
    return``): only the handler's own top-level statements are read;
  * ``functools.partial`` targets, ``threading.Timer`` re-arming, a loop in a helper the target
    calls, asyncio task loops (the session heartbeat of composer_mcp is the one known; it is driven by
    CASES in test_tick_threads_survive.py), a ``park(on_tick=, **kw)`` is flagged although it may pass both (a false positive),
    a ``with suppress(...)`` body counts as unhandled (another false positive);
  * files under a ``tests``, ``build``, ``dist``, ``venv`` folder and files named ``test_*.py``
    are not read (``git ls-files`` shows only tests there today).
Scan (a) sees only a ``park`` call spelled ``park(...)`` or ``<anything>.park(...)``.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
from typing import Iterator

import pytest

ROOT = Path(__file__).resolve().parents[2]
SKIP_DIRS = {"node_modules", ".venv", "venv", "build", "dist", "site-packages", "__pycache__",
             "tests"}


def source_files(root: Path = ROOT) -> Iterator[Path]:
    """Every non-test ``.py`` file under ``root`` (no hidden folders, no ``tests`` folders)."""
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS and not x.startswith("."))
        for f in sorted(files):
            if (f.endswith(".py") and not f.startswith("test_") and not f.endswith("_test.py")
                    and f != "conftest.py"):
                yield Path(d) / f


def _call_name(call: ast.Call) -> str | None:
    fn = call.func
    return fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)


def _qualified_names(tree: ast.AST) -> dict[ast.AST, str]:
    """Map every function node to its qualified name: ``Class.method``, ``outer.inner``."""
    out: dict[ast.AST, str] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{prefix}.{child.name}" if prefix else child.name
                if not isinstance(child, ast.ClassDef):
                    out[child] = name
                visit(child, name)
            else:
                visit(child, prefix)

    visit(tree, "")
    return out


def _enclosing_functions(tree: ast.AST) -> dict[ast.AST, str]:
    """Map every node to the QUALIFIED name of the function it sits in ('' at module level)."""
    qual = _qualified_names(tree)
    out: dict[ast.AST, str] = {}

    def visit(node: ast.AST, current: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = qual.get(child, current)
            out[child] = name
            visit(child, name)

    visit(tree, "")
    return out


# --------------------------------------------------------------------------- #
# scan (a): park(on_tick=) must pass name and bus
# --------------------------------------------------------------------------- #
#: park calls that may pass no name/bus, each with its reason. (relative path, QUALIFIED enclosing function)
PARK_ALLOW = {
    ("python/composeio/source_bus.py", "_selftest"):
        "park's own self-test drives it bare, on purpose, to test the unnamed case",
    ("python/composeio/source_bus.py", "_selftest._runner2"):
        "the same self-test (a nested helper of it)",
    ("compose_projects/intelligence/launcher/monitor.py", "HarnessMonitor.run_forever"):
        "the harness monitor is pure logic over injected callables and holds no bus by design "
        "(its docstring); it is guarded and logs, but cannot publish a health state",
    ("services/can_mqtt_bridge/bridge.py", "CANMQTTBridge._status_loop"):
        "the bridge holds a raw MQTT client, not a ComposeIO bus; a missing status publication "
        "is itself its signal (the comment in _status_loop)",
}


def park_calls_without_health(source: str) -> list[tuple[int, str]]:
    """(line, enclosing function) of each ``park(..., on_tick=...)`` lacking ``name`` or ``bus``.
    A ``park(stop)`` with no ``on_tick`` runs no tick, so there is nothing to guard or report."""
    tree = ast.parse(source)
    where = _enclosing_functions(tree)
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node) == "park":
            kws = {k.arg for k in node.keywords}
            if "on_tick" in kws and not {"name", "bus"} <= kws:
                bad.append((node.lineno, where.get(node, "")))
    return bad


def _scan_a() -> tuple[int, list[str]]:
    seen, bad = 0, []
    for path in source_files():
        text = path.read_text(encoding="utf-8")
        if "park" not in text:
            continue
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(text)
        seen += sum(1 for n in ast.walk(tree) if isinstance(n, ast.Call)
                    and _call_name(n) == "park"
                    and "on_tick" in {k.arg for k in n.keywords})
        for line, func in park_calls_without_health(text):
            if (rel, func) not in PARK_ALLOW:
                bad.append(f"{rel}:{line} (in {func or 'module level'})")
    return seen, bad


# --------------------------------------------------------------------------- #
# scan (b): a thread target whose while loop has no exception handling
# --------------------------------------------------------------------------- #
#: Thread targets whose loop is not a periodic tick that must survive an exception, or which
#: handle it in a way the scan cannot read. (relative path, QUALIFIED target function name): reason.
#: A short list; every entry has a reason, and an entry that admits a known gap names the gap (KNOWN GAP).
#: Adding to it is a decision, and an entry that no longer matches fails the test.
THREAD_ALLOW = {
    ("python/composeio/source_bus.py", "park"):
        "park IS the guard: the loop calls the guarded tick wrapper (the lambda in "
        "start_tick_thread resolves to it)",
    ("tools/publication_scan.py", "_end_with_stdin"):
        "waits for standard input to close, then ends the process; not a tick",
    ("python/composeio/transport_synthetic.py", "SyntheticTransport._generation_loop"):
        "a test/demo generator: a failure is logged, clears _running and ends it on purpose",
    ("python/composeio/transport_replay.py", "ReplayTransport._playback_loop"):
        "a replay transport: a failure is logged, clears _running and ends it on purpose",
    ("python/composeio/transport_mqtt.py", "MQTTTransport._retry_main"):
        "held-queue retry: one try around the whole loop logs and ends it, and its finally clears "
        "_retry_active so the next held send starts a new thread; not periodic",
    ("python/composeio/render/widgets/terminal.py", "TerminalWidget._read_loop"):
        "PTY reader: a read error ends the session by design and the widget shows 'disconnected'",
    ("python/compose_plugins/compose_plugins/runner.py", "_Writer.run"):
        "the one writer of a plug-in's link: it blocks on its queue and writes what is there, not a "
        "periodic tick; a write error (OSError, a TimeoutError among them) ends it on purpose and "
        "is reported as the plug-in's status by `_broken` (found when this scan met the host's "
        "queue-and-writer change)",
    ("python/composeio/peer/hub.py", "PeerHub._accept_loop"):
        "socket accept loop: ends when the listening socket closes (OSError), by design",
    ("python/composeio/peer/frame.py", "MuxConn._writer"):
        "blocks on a condition and writes queued frames, not a periodic tick; send errors are "
        "handled inside the loop and end the connection by design",
    ("compose_projects/intelligence/console/data_sources.py", "DataSourceSupervisor._guarded"):
        "the supervisor of one source: it catches BaseException around src.run() on purpose, "
        "logs the crash once and does not restart it (CXC-SOB-RUN-BLOCKS)",
    ("services/can_mqtt_bridge/stress.py", "cmd_contention.throttle_loop"):
        "a stress-test harness script, not a service",
    ("services/can_mqtt_bridge/stress.py", "cmd_ackstarve.ack_loop"):
        "a stress-test harness script, not a service",
    ("services/wake_word/detector.py", "WakeWordDetector._listen_loop"):
        "the loop only sleeps while the audio callback does the work; the callback has its own "
        "try/except and the stream open is inside a try",
}


def _walk_no_defs(node: ast.AST) -> Iterator[ast.AST]:
    """Walk ``node`` without entering nested functions, lambdas or classes."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        yield child
        yield from _walk_no_defs(child)


def _handler_keeps_going(h: ast.ExceptHandler) -> bool:
    ty = h.type
    if ty is None:
        names = {"BaseException"}
    else:
        elts = ty.elts if isinstance(ty, ast.Tuple) else [ty]
        names = {e.attr if isinstance(e, ast.Attribute) else getattr(e, "id", "") for e in elts}
    if not names & {"Exception", "BaseException"}:
        return False
    return not any(isinstance(s, (ast.Raise, ast.Return, ast.Break)) for s in h.body)


#: Functions whose RESULT is a guarded tick: ``source_bus.guarded_tick`` and the one guard of
#: compose_plugins (``runner.survive_poll``), which cannot import the first.
GUARD_FACTORIES = {"guarded_tick", "survive_poll"}


def _guard_names(fn: ast.AST) -> set[str]:
    """Local names bound to a guard: ``tick = guarded_tick(f, ...)`` in the function's own body."""
    return {t.id for a in _walk_no_defs(fn)
            if isinstance(a, ast.Assign) and isinstance(a.value, ast.Call)
            and _call_name(a.value) in GUARD_FACTORIES
            for t in a.targets if isinstance(t, ast.Name)}


def _loop_is_handled(loop: ast.While, guards: set[str] = frozenset()) -> bool:
    """A ``try`` with a keep-going ``except Exception`` in the loop, or a call, in the loop, of a
    local name bound to a guard (``tick = guarded_tick(f)`` ... ``while ...: tick()``)."""
    return any((isinstance(n, ast.Try) and any(_handler_keeps_going(h) for h in n.handlers))
               or (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in guards)
               for n in _walk_no_defs(loop))


def thread_targets(tree: ast.AST) -> list[tuple[int, str, list[ast.AST]]]:
    """(line, label, [resolved function nodes]) for every Thread target and Thread.run."""
    funcs: dict[str, list[ast.AST]] = {}
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs.setdefault(n.name, []).append(n)
    found: list[tuple[int, str, list[ast.AST]]] = []
    for n in ast.walk(tree):
        if isinstance(n, ast.ClassDef) and any(ast.unparse(b).split(".")[-1] == "Thread"
                                               for b in n.bases):
            runs = [m for m in n.body if isinstance(m, ast.FunctionDef) and m.name == "run"]
            found.append((n.lineno, f"class {n.name}", runs))
        if isinstance(n, ast.Call) and _call_name(n) == "Thread":
            target = {k.arg: k.value for k in n.keywords}.get("target")
            if target is None:
                continue
            label = ast.unparse(target)
            if isinstance(target, ast.Lambda) and isinstance(target.body, ast.Call):
                target = target.body.func                  # target=lambda: f(...) -> f
            if (isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)
                    and target.value.id == "self"):
                key = target.attr
            elif isinstance(target, ast.Name):
                key = target.id
            else:
                key = ""
            found.append((n.lineno, label, funcs.get(key, []) if key else []))
    return found


def unguarded_thread_loops(source: str) -> tuple[list[tuple[int, str, str, int]], int]:
    """([(thread line, label, QUALIFIED function name, while line)], number of unresolved targets)."""
    tree = ast.parse(source)
    qual = _qualified_names(tree)
    bad, unresolved = [], 0
    for line, label, fns in thread_targets(tree):
        if not fns:
            unresolved += 1
        for fn in fns:
            guards = _guard_names(fn)
            for loop in (n for n in _walk_no_defs(fn) if isinstance(n, ast.While)):
                if not _loop_is_handled(loop, guards):
                    bad.append((line, label, qual[fn], loop.lineno))
    return bad, unresolved


def thread_loop_allowed(rel: str, func: str) -> bool:
    """The allow-list lookup of scan (b): (path relative to the root, QUALIFIED function name)."""
    return (rel, func) in THREAD_ALLOW


def _scan_b(root: Path = ROOT) -> tuple[int, int, list[str], set[tuple[str, str]]]:
    targets = unresolved_total = 0
    bad: list[str] = []
    used: set[tuple[str, str]] = set()
    for path in source_files(root):
        text = path.read_text(encoding="utf-8")
        if "Thread" not in text:
            continue
        rel = path.relative_to(root).as_posix()
        targets += len(thread_targets(ast.parse(text)))
        found, unresolved = unguarded_thread_loops(text)
        unresolved_total += unresolved
        for line, label, func, wline in found:
            if thread_loop_allowed(rel, func):
                used.add((rel, func))
            else:
                bad.append(f"{rel}:{line} Thread({label}) -> {func}(), while at line {wline}")
    return targets, unresolved_total, bad, used


# --------------------------------------------------------------------------- #
# the scans must be able to FAIL: planted violations, then the real tree
# --------------------------------------------------------------------------- #
def test_scan_a_flags_a_park_call_without_name_or_bus():
    planted = (
        "from composeio import source_bus\n"
        "def run(stop, b):\n"
        "    source_bus.park(stop, poll_s=1.0, on_tick=tick)\n"                  # neither
        "    source_bus.park(stop, poll_s=1.0, on_tick=tick, name='x')\n"         # no bus
        "    source_bus.park(stop, poll_s=1.0, on_tick=tick, name='x', bus=b)\n"  # ok
        "    source_bus.park(stop)\n"                                             # no tick: ok
    )
    assert park_calls_without_health(planted) == [(3, "run"), (4, "run")]


def test_scan_b_flags_a_thread_loop_without_exception_handling():
    planted = (
        "import threading\n"
        "class S:\n"
        "    def start(self):\n"
        "        threading.Thread(target=self._bare).start()\n"
        "        threading.Thread(target=self._guarded).start()\n"
        "        threading.Thread(target=self._narrow).start()\n"
        "        threading.Thread(target=self._gives_up).start()\n"
        "        threading.Thread(target=lambda: self._via_lambda()).start()\n"
        "        threading.Thread(target=other.elsewhere).start()\n"
        "    def _bare(self):\n"
        "        while not self.stop.wait(1):\n"
        "            self.work()\n"
        "    def _guarded(self):\n"
        "        while not self.stop.wait(1):\n"
        "            try:\n"
        "                self.work()\n"
        "            except Exception:\n"
        "                pass\n"
        "    def _narrow(self):\n"
        "        while not self.stop.wait(1):\n"
        "            try:\n"
        "                self.work()\n"
        "            except OSError:\n"
        "                pass\n"
        "    def _gives_up(self):\n"
        "        while True:\n"
        "            try:\n"
        "                self.work()\n"
        "            except Exception:\n"
        "                return\n"
        "    def _via_lambda(self):\n"
        "        while True:\n"
        "            self.work()\n"
        "class T(threading.Thread):\n"
        "    def run(self):\n"
        "        while True:\n"
        "            self.work()\n"
    )
    bad, unresolved = unguarded_thread_loops(planted)
    assert sorted(f for _l, _lab, f, _w in bad) == ["S._bare", "S._gives_up", "S._narrow",
                                                    "S._via_lambda", "T.run"]
    assert unresolved == 1                      # other.elsewhere: named, not resolved


def test_an_allow_listed_bare_name_in_a_new_class_is_not_covered():
    """The allow-list is keyed on the QUALIFIED name: a new class whose loop is called ``_run`` (a
    name already allowed for ``PeerLink``) is a new, unguarded loop and stays red."""
    planted = (
        "import threading\n"
        "class NewLink:\n"
        "    def start(self):\n"
        "        threading.Thread(target=self._run).start()\n"
        "    def _run(self):\n"
        "        while True:\n"
        "            self.work()\n"
    )
    bad, _unresolved = unguarded_thread_loops(planted)
    assert [func for _l, _lab, func, _w in bad] == ["NewLink._run"]
    assert ("python/composeio/peer/link.py", "NewLink._run") not in THREAD_ALLOW


_BARE_LOOP = (
    "import threading\n"
    "class {cls}:\n"
    "    def start(self):\n"
    "        threading.Thread(target=self._accept_loop).start()\n"
    "    def _accept_loop(self):\n"
    "        while True:\n"
    "            self.work()\n"
)


def test_the_real_allow_list_lookup_is_by_qualified_name_not_bare_name(tmp_path):
    """The shadow case, through the REAL lookup: ``PeerHub._accept_loop`` in peer/hub.py is allowed
    by name; a NEW class in that same file whose loop is also called ``_accept_loop`` is a new,
    unguarded loop and must stay red. Goes red if matching falls back to the bare function name.
    The same file is read twice, first with the allowed class (the positive control: the scan
    does let an allowed loop through, so a red below is the lookup's doing)."""
    assert ("python/composeio/peer/hub.py", "PeerHub._accept_loop") in THREAD_ALLOW
    rel = "python/composeio/peer/hub.py"
    (tmp_path / "python/composeio/peer").mkdir(parents=True)
    plant = tmp_path / rel

    plant.write_text(_BARE_LOOP.format(cls="PeerHub"), encoding="utf-8")
    _t, _u, bad, used = _scan_b(tmp_path)
    assert bad == [] and used == {(rel, "PeerHub._accept_loop")}, (bad, used)

    plant.write_text(_BARE_LOOP.format(cls="OtherHub"), encoding="utf-8")
    _t, _u, bad, used = _scan_b(tmp_path)
    assert len(bad) == 1 and "OtherHub._accept_loop" in bad[0], bad
    assert used == set()


def test_a_loop_that_calls_a_guard_bound_in_its_own_function_is_handled():
    """``tick = guarded_tick(f)`` then ``while ...: tick()`` reaches the guard; a name that is not
    bound to a guard in that function (a parameter, a global, a method) does not count."""
    planted = (
        "import threading\n"
        "class S:\n"
        "    def start(self):\n"
        "        threading.Thread(target=self._guarded).start()\n"
        "        threading.Thread(target=self._survived).start()\n"
        "        threading.Thread(target=self._not_bound).start()\n"
        "        threading.Thread(target=self._other_call).start()\n"
        "    def _guarded(self):\n"
        "        tick = guarded_tick(self.work, name='x')\n"
        "        while not self.stop.wait(1):\n"
        "            tick()\n"
        "    def _survived(self):\n"
        "        tick = runner.survive_poll(self.work, 'x')\n"
        "        while not self.stop.wait(1):\n"
        "            tick()\n"
        "    def _not_bound(self):\n"
        "        while not self.stop.wait(1):\n"
        "            tick()\n"
        "    def _other_call(self):\n"
        "        tick = make_something(self.work)\n"
        "        while not self.stop.wait(1):\n"
        "            tick()\n"
    )
    bad, _unresolved = unguarded_thread_loops(planted)
    assert sorted(f for _l, _lab, f, _w in bad) == ["S._not_bound", "S._other_call"]


def test_the_scans_read_the_real_tree():
    """A positive control: a scan that finds nothing because it walks nothing would also be green."""
    files = list(source_files())
    assert len(files) > 300, f"only {len(files)} source files found under {ROOT}"
    seen, _bad = _scan_a()
    assert seen >= 15, f"scan (a) saw only {seen} park(on_tick=) calls"
    targets, unresolved, _bad_b, _used = _scan_b()
    assert targets >= 40, f"scan (b) saw only {targets} thread targets"
    assert unresolved < targets


def test_every_park_tick_passes_name_and_bus():
    seen, bad = _scan_a()
    assert not bad, (
        "park(on_tick=) without name and bus: the tick is guarded but the source does not say "
        "failing/ok/stopped as state ([CXC-SOB-TICK-HEALTH]). Pass name=SRC, bus=<its bus>:\n  "
        + "\n  ".join(bad))


def test_every_thread_loop_handles_an_exception_or_is_on_the_allow_list():
    targets, unresolved, bad, used = _scan_b()
    assert not bad, (
        "a thread target with a `while` loop and no exception handling inside it: one exception "
        "ends the thread silently ([CXC-SOB-TICK-SURVIVES]). Run the tick through "
        "source_bus.park(on_tick=, name=, bus=) or start_tick_thread, or (only with a reason) "
        "add it to THREAD_ALLOW in this file:\n  " + "\n  ".join(bad))
    stale = sorted(set(THREAD_ALLOW) - used)
    assert not stale, f"THREAD_ALLOW entries that no longer match any loop (remove them): {stale}"
