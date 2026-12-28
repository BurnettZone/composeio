"""The next unguarded tick loop fails CI: three scans that FIND loops instead of listing them.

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

(c) EVERY ``while`` loop, in any function (a thread target or not, the main thread included, async
    functions included, and module level), whose body sleeps or waits (``sleep``, ``wait``,
    ``wait_for``, ``select``, a queue ``get`` with a timeout) must reach the guard (a call, in the loop,
    of ``guarded_tick`` / ``survive_poll`` / ``park`` / ``start_tick_thread`` / the hub's one try/except
    ``_survive``, or of a local bound to one of them, or of ``self.X`` where ``self.X = guarded_tick(...)``
    is written in the same file), or hold a keep-going ``except Exception`` ONLY in a file of the three
    exempt packages composebus, compose_plugins and service_hub (the one try/except of the guard itself; a
    hand-copy anywhere else is reported), or be on ``LOOP_ALLOW`` with a reason. A Tk ``after`` chain (a
    function that re-arms itself through ``after``, directly or through a cycle of such functions in its
    file) must call the guard (a re-arm in a ``finally`` keeps the chain alive but is NOT a guard: Tk
    prints a traceback per failed tick and nothing says ``failing``), or be on ``AFTER_ALLOW`` with a
    reason. An allow-list entry that matches no loop fails the test.

WHAT SCAN (c) CANNOT SEE (so a green run is not a proof; the repository's own review found more than one
unguarded loop per round before this scan existed, so read this list):
  * a loop whose waiting is done in a CALLED helper (``while running: step(); pace()``): the loop has
    no sleep of its own, so it is not read (RenderApp.run is one: the scan sees only ``_pace``);
  * a loop with no wait at all (a busy loop) and a ``for`` loop over an endless iterator, recursion,
    ``threading.Timer`` re-arming, ``loop.call_later`` / ``call_at`` chains and asyncio tasks that
    re-create themselves: only ``while`` loops and Tk ``after`` chains are looked for;
  * an ``after`` chain through a callback the scan cannot name (a variable, a ``functools.partial``), or
    a chain between files, or two functions sharing a bare name in one file (matched by bare name);
  * a guard is recognised by NAME, never by what it is: an UNRELATED call that happens to be named ``park``,
    ``_survive``, ``guarded_tick``, ``survive_poll`` or ``start_tick_thread`` (``car.park()``), or a ``self.X``
    that shares its name with a guard attribute written anywhere in the same file, counts as the guard;
  * a guard bound in an OUTER function, or held on an object other than ``self``, is not seen (the loop is
    then reported: allow-list it);
  * an ALIASED wait: ``from time import sleep as nap`` ... ``nap(1)``, or ``s = time.sleep`` ... ``s(1)``: the
    scan matches the call NAME (``sleep``, ``wait``, ``wait_for``, ``select``, a ``get`` with a timeout), so a
    loop that waits only through an alias is not seen as a sleeping loop at all (none in the tree today);
    aliases of ``park`` and ``guarded_tick`` are the same blind spot, as under (b);
  * what a keep-going ``except Exception`` DOES (``pass`` counts) and what it wraps: a ``try`` anywhere in
    the loop counts, even one around the sleep only; a handler that ends the loop under an ``if``;
  * one allow-list entry covers EVERY sleeping loop written directly in that function, so a second loop
    added to an allowed function is not reported;
  * files under ``tests``, ``build``, ``dist``, ``venv`` folders and ``test_*.py`` files, code generated at
    run time and files outside the repository (the same limits as (b));
  * main-thread loops and Tk ``after`` chains ARE read (they were the finds of every review round that
    scan (b), which reads thread targets only, could not make).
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
    ("python/composebus/composebus/tick.py", "park"):
        "park IS the guard: the loop calls the guarded tick wrapper (the lambda in "
        "start_tick_thread resolves to it); moved from composeio.source_bus, which re-exports it",
    ("tools/publication_scan.py", "_end_with_stdin"):
        "waits for standard input to close, then ends the process; not a tick",
    ("python/composeio/transport_synthetic.py", "SyntheticTransport._generation_loop"):
        "a test/demo generator: a failure is logged, clears _running and ends it on purpose",
    ("python/composeio/transport_replay.py", "ReplayTransport._playback_loop"):
        "a replay transport: a failure is logged, clears _running and ends it on purpose",
    ("python/composeio/render/widgets/terminal.py", "TerminalWidget._read_loop"):
        "PTY reader: a read error ends the session by design and the widget shows 'disconnected'",
    ("python/compose_plugins/compose_plugins/runner.py", "_Writer.run"):
        "the one writer of a plug-in's link: it blocks on its queue and writes what is there, not a "
        "periodic tick; a write error (OSError, a TimeoutError among them) ends it on purpose and "
        "is reported as the plug-in's status by `_broken` (found when this scan met the host's "
        "queue-and-writer change)",
    ("python/compose_plugins/compose_plugins/runner.py", "StatusTeller._run"):
        "(contract 0.7) the one thread that tells a plug-in's statuses to the host: it blocks on its "
        "queue, not a periodic tick; each call of the host's hook is in StatusTeller._tell, which "
        "catches every exception (logged once per kind, counted), so none ends the loop",
    ("python/composebus/composebus/peer/hub.py", "PeerHub._accept_loop"):
        "socket accept loop: ends when the listening socket closes (OSError), by design",
    ("python/composebus/composebus/peer/frame.py", "MuxConn._writer"):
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
# scan (c): EVERY `while` loop that sleeps or waits, on any thread; and every Tk `after` re-arm chain
# --------------------------------------------------------------------------- #
#: Calls that make a loop a timed one: ``time.sleep`` / ``asyncio.sleep`` / ``Event.wait`` /
#: ``Condition.wait`` / ``wait_for`` / ``select``; a queue ``get`` with a timeout is added by `_is_wait`.
WAIT_CALLS = {"sleep", "wait", "wait_for", "select"}

#: Names whose call REACHES the guard: the factories ``scan (b)`` knows, the hub's own ``_survive`` (the
#: one try/except of service_hub, which cannot import composeio), and ``park`` / ``start_tick_thread``.
C_GUARD_FACTORIES = GUARD_FACTORIES | {"_survive"}
C_GUARD_CALLS = {"guarded_tick", "survive_poll", "_survive", "park", "start_tick_thread"}

#: Loops that need not reach the guard, each with its reason. (relative path, QUALIFIED function). One entry
#: covers every sleeping loop written directly in that function. An entry that matches no loop fails.
LOOP_ALLOW = {
    # -- the guard itself and the package exemptions that hold their own single try/except are NOT here:
    #    they are recognised by their keep-going ``except Exception`` (composebus, compose_plugins, service_hub).
    ("python/composebus/composebus/tick.py", "park"):
        "park IS the guard: its loop calls the guarded tick wrapper",
    # -- waits for a state, then ends: not a periodic tick
    ("compose_projects/carousel/kiosk.py", "SceneRunner._kill_locked"):
        "waits (bounded) for a child to exit after a signal; ends when it has",
    ("compose_projects/intelligence/console/console_supervisor.py", "ConsoleSupervisor.stop"):
        "waits (bounded) for a child to exit; ends when it has",
    ("compose_projects/intelligence/console/data_sources.py", "<module>"):
        "the `__main__` keep-alive of the console data layer (`time.sleep(3600)`): the work is on the "
        "supervisor's source threads",
    ("compose_projects/intelligence/console/data_sources.py", "DataSourceSupervisor._guarded"):
        "the supervisor of one source: catches BaseException around src.run() on purpose and does not "
        "restart it (CXC-SOB-RUN-BLOCKS); its loop only waits for the stop",
    ("compose_projects/intelligence/host/_stub_child.py", "main"):
        "a test stub child process that sleeps until it is killed",
    ("compose_projects/intelligence/launcher/launcher.py", "_proxy_harness.drain"):
        "drains a child's pipe with select until it closes; ends there, not a tick",
    ("compose_projects/intelligence/publisher/memory_monitor.py", "main"):
        "the loop it covers is the bounded (2 s) wait for the broker to connect in `--once`; it ends by "
        "deadline. The monitor proper is `run()`, which parks and is guarded",
    ("compose_projects/intelligence/publisher/singleton.py", "acquire_singleton_reclaiming"):
        "bounded retry of one lock acquisition; ends by deadline",
    ("compose_projects/intelligence/publisher/singleton.py", "_supersede_verified"):
        "bounded wait for a predecessor to exit; ends by deadline",
    ("compose_projects/intelligence/publisher/singleton.py", "_await_record"):
        "bounded wait (min(grace, 2 s) plus one poll) for a holder's record to be written; ends by deadline",
    ("compose_projects/intelligence/publisher/tail_follow.py", "follow_lines"):
        "the generator its callers drive: it only yields complete lines and calls the idle hook; the work "
        "of each caller runs through the guard (transcript_publisher: idle and busy hooks; "
        "deliverable_monitor: its per-line tick; CASES: transcript_publisher idle hook and busy path, "
        "deliverable_monitor.run per-line work)",
    ("compose_projects/intelligence/tools/project_validator.py", "main"):
        "the loop it covers is the bounded (2 s) wait for the broker to connect in `--once`; it ends by "
        "deadline",
    ("compose_projects/intelligence/tools/terminal_census.py", "_drain"):
        "drains a pty with select until it closes; ends there, not a tick",
    ("docs/r503/impl-test/driver-fable-by-sonnet.py", "R503UartDriver._read_exact"):
        "a test driver script under docs/: a bounded read",

    ("examples/fingerprint/roundtrip_no_mangling.py", "BusListener.wait_for_subscribed"):
        "an example script: a bounded wait for a condition",
    ("examples/fingerprint/roundtrip_no_mangling.py", "BusListener.wait_for_terminal"):
        "an example script: a bounded wait for a condition",
    ("python/compose_plugins/compose_plugins/conformance.py", "wait_for"):
        "the conformance harness: a bounded wait for a condition in a test run",
    ("python/compose_plugins/compose_plugins/runner.py", "_Writer._next"):
        "blocks on its queue for the next item to write; ends with the writer, not a periodic tick",
    ("python/compose_plugins/compose_plugins/runner.py", "StatusTeller._run"):
        "(contract 0.7) blocks on its queue for a plug-in's next status to tell; ends when the "
        "plug-in is stopped and nothing is queued, or at close; not a periodic tick",
    ("python/compose_plugins/compose_plugins/lifecycle.py", "_DomainLock.acquire"):
        "(contract 0.7) a plug-in lock's acquire: it waits on its condition until the lock is free "
        "or its timeout ends (the dispatch thread never waits: a lock held by another thread is "
        "refused before the loop); not a periodic tick, and a raise ends the one call",
    ("python/compose_plugins/compose_plugins/requests.py", "Owner._next"):
        "request and reply (contract 0.7): the owner's one worker blocks on its queue for the "
        "next request; ends with Owner.close(), not a periodic tick",
    ("python/compose_plugins/compose_plugins/requests.py", "Asker._await"):
        "request and reply (contract 0.7): the bounded wait of ONE ask for its one outcome, in the "
        "caller's own thread, which ends at deadline + reply_grace_s at the latest; not a tick, and "
        "an exception in it goes to the caller of ask",
    ("python/composeio/app.py", "ComposeApp.run_forever"):
        "keep-alive idle of the main thread: the work is on other threads (each reaches the guard); "
        "Ctrl-C ends it",
    ("python/composeio/cli.py", "cmd_device_restart"):
        "a command-line wait for a device to come back: bounded, the operator sees the result",
    ("python/composeio/decision_extractor/extractor.py", "tail"):
        "a command-line tail (`--tail`): one exception ends it LOUDLY on the console with a traceback and "
        "the operator re-runs it; no service depends on it",
    ("python/composeio/transport_uart.py", "UARTTransport._read_loop"):
        "a blocking serial read loop (a 256-byte read, not a periodic tick): every Exception while it "
        "runs is logged at ERROR and the loop pauses 0.5 s before it reads again; it ends when `_running` is cleared",
    ("services/can_mqtt_bridge/bridge.py", "CANMQTTBridge.run"):
        "the CAN receive loop (a 0.1 s `read_frame` timeout is its pacing, not a periodic tick): every "
        "Exception is logged at ERROR and the loop pauses 0.5 s before it reads again; it ends when "
        "`_running` is cleared",
    ("python/composeio/media_lane_mqtt.py", "MQTTMediaLane._stop"):
        "bounded (at most STOP_TIMEOUT_S, 1.5 s, of which the loop is the last 0.5 s) wait for a media "
        "lane's late connections to end while it asks each to end again; it ends by deadline and runs "
        "only inside stop(), not a tick (abort() catches its own errors)",
    ("python/composeio/fleet.py", "poll_fleet"):
        "the loop it covers is the bounded wait (`connect_timeout`) for the transport to connect, before "
        "the one report is built; it ends by deadline",
    ("python/composeio/paho_compat.py", "NetworkLoop._run"):
        "the supervisor of the paho network loop itself: it re-runs `loop_forever` after any Exception with "
        "a backoff (min..max delay), logs each crash at ERROR, marks the link down and reconnects on a "
        "fresh socket; it has no periodic work of its own and ends only when `stop()` is called",
    ("python/composeio/paho_compat.py", "NetworkLoop.stop"):
        "waits (bounded) for the network thread to end",
    ("python/composebus/composebus/peer/frame.py", "MuxConn._writer"):
        "blocks on a condition and writes queued frames, not a periodic tick; a send error ends the "
        "connection by design",
    ("python/composeio/ptycore.py", "PtyChild.shutdown"):
        "waits (bounded) for a child to exit; ends when it has",
    ("python/composeio/render/engine/runtime.py", "_pace"):
        "frame pacing for RenderApp.run, the interactive window's 60 fps frame loop (its own `while` calls "
        "`_pace`, so this scan sees only this helper): one exception ends the window, which is visible on "
        "screen at once and no unattended source stays silent; the headless daemon is HeadlessRuntime.run, "
        "which IS guarded",
    ("python/composeio/render/widgets/media_view.py", "_Feed.run"):
        "the reader of a camera feed: the whole pass sits in `except Exception`, which counts the error and goes on "
        "to the next pause (0.25 s doubling to 5 s); the widget shows a feed that does not deliver as not live; the "
        "loop ends when its stop event is set",
    ("python/composeio/render/widgets/terminal.py", "TerminalWidget._read_loop"):
        "PTY reader: a read error ends the session by design and the widget shows 'disconnected'",
    ("python/composeio/transport_mcp.py", "MCPConnector._serve"):
        "keeps a stdio MCP session open until it closes; not a tick",
    ("python/composeio/web.py", "WebBusModule._handle_sse"):
        "one HTTP request's event stream: a failure ends that request, the next request starts a new one",
    ("python/scripts/dradis_scenario.py", "run_scenario"):
        "a scripted demo scenario: it ends with the script",
    ("services/bus_storage/change_notify.py", "AssetChangeNotifier._await_connection"):
        "a bounded wait for the broker connection at start; ends by deadline",
    ("services/can_mqtt_bridge/stress.py", "cmd_contention.throttle_loop"):
        "a stress-test harness script, not a service",
    ("services/can_mqtt_bridge/stress.py", "cmd_ackstarve.ack_loop"):
        "a stress-test harness script, not a service",
    ("services/composer_mcp/composer_mcp/server.py", "run_fallback_server.handle_sse"):
        "one SSE request's keep-alive stream: a failure ends that request only",
    ("services/fingerprint_service/local_live_demo.py", "main"):
        "a local live demo script: it ends with the script",
    ("services/print_services/bus.py", "BusClient.connect"):
        "a bounded connect wait",
    ("services/print_services/sdcp.py", "_get_status_async"):
        "one status request awaited with a timeout; ends with the request",
    ("services/storage_monitor/__main__.py", "main"):
        "keep-alive idle of the main thread: the ticks are on start_tick_thread (guarded)",
    ("services/time_service/__main__.py", "main"):
        "keep-alive idle of the main thread: the ticks are on start_tick_thread (guarded)",
    ("services/uart_mqtt_bridge/bridge.py", "UartMqttBridge.run"):
        "keep-alive idle of the main thread: the work is on the reader and writer threads and the "
        "config-watch thread (guarded)",
    ("services/wake_word/detector.py", "main"):
        "keep-alive idle of the main thread: the listening is on the detector thread",
    ("services/wake_word/detector.py", "WakeWordDetector._listen_loop"):
        "the loop only sleeps while the audio callback does the work; the callback has its own "
        "try/except and the stream open is inside a try",
}
#: Tk ``after`` re-arming chains that need no guard, each with its reason. (relative path, QUALIFIED function).
AFTER_ALLOW = {
    ("simulator/app.py", "SimulatorApp._jump_led_blink_tick"):
        "a blinking LED in the simulator window: a stuck LED is visible on screen at once and it "
        "publishes nothing",
    ("simulator/gauge_widget.py", "GaugeWidget._animate"):
        "a 60 fps drawing animation: a failure is visible on screen, nothing is published",
    ("simulator/coordinate_entry.py", "SevenSegmentDisplay._start_flash"):
        "a 400 ms entry-field flash: visible on screen, nothing is published",
    ("simulator/button_panel.py", "ButtonWidget._blink_tick"):
        "a button blink: visible on screen, nothing is published",
}


def _is_wait(call: ast.Call) -> bool:
    name = _call_name(call)
    if name in WAIT_CALLS:
        return True
    if name != "get":
        return False
    block = call.args[0] if call.args else None             # queue.get(True, 1.0): block, timeout
    return (any(k.arg == "timeout" for k in call.keywords)
            or (len(call.args) >= 2 and isinstance(block, ast.Constant) and block.value is True))


def _calls_a_guard(nodes: Iterator[ast.AST], guards: set[str]) -> bool:
    """A call to a guard (``guarded_tick(...)``, ``park(...)``, ...) or to a local bound to one."""
    return any(isinstance(n, ast.Call)
               and (_call_name(n) in C_GUARD_CALLS
                    or (isinstance(n.func, ast.Name) and n.func.id in guards)
                    or (isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name)
                        and n.func.value.id == "self" and f"self.{n.func.attr}" in guards))
               for n in nodes)


def _bound_guards(fn: ast.AST) -> set[str]:
    return {t.id for a in _walk_no_defs(fn)
            if isinstance(a, ast.Assign) and isinstance(a.value, ast.Call)
            and _call_name(a.value) in C_GUARD_FACTORIES
            for t in a.targets if isinstance(t, ast.Name)}


def _self_guards(tree: ast.AST) -> set[str]:
    """``self.X = guarded_tick(...)`` anywhere in the file: the guard held on ``self``, as ``self.X``. Matched
    by the attribute NAME, so a ``self.X()`` call in a method of the same file counts."""
    return {f"self.{t.attr}" for a in ast.walk(tree)
            if isinstance(a, ast.Assign) and isinstance(a.value, ast.Call)
            and _call_name(a.value) in C_GUARD_FACTORIES
            for t in a.targets
            if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self"}


#: The three packages that cannot import the guard and so hold its ONE try/except themselves. Only a file
#: under one of these may be handled by a keep-going ``except Exception``; anywhere else it is a hand-copy
#: of the guard, which [CXC-SOB-TICK-SURVIVES] makes a review reject, and the loop is reported.
EXEMPT_PREFIXES = ("python/composebus/", "python/compose_plugins/", "services/service_hub/")


def _is_exempt(rel: str) -> bool:
    return rel.startswith(EXEMPT_PREFIXES)


def _keeps_going(nodes: Iterator[ast.AST], exempt: bool = False) -> bool:
    """A keep-going ``except Exception`` counts only where ``exempt`` (the file is in an exempt package)."""
    return exempt and any(isinstance(n, ast.Try) and any(_handler_keeps_going(h) for h in n.handlers)
                          for n in nodes)


def sleeping_loops_unguarded(source: str, exempt: bool = False) -> list[tuple[str, int]]:
    """[(QUALIFIED function, while line)] of every ``while`` loop that sleeps or waits and does not reach a
    guard (nor, in an ``exempt`` package only, hold a keep-going ``except Exception``). A loop at module
    level is ``<module>``."""
    tree = ast.parse(source)
    qual = _qualified_names(tree)
    scopes: list[tuple[str, ast.AST]] = [("<module>", tree)] + [(q, f) for f, q in qual.items()]
    bad = []
    held = _self_guards(tree)
    for name, scope in scopes:
        guards = _bound_guards(scope) | held
        for loop in (n for n in _walk_no_defs(scope) if isinstance(n, ast.While)):
            body = list(_walk_no_defs(loop))
            if not any(isinstance(n, ast.Call) and _is_wait(n) for n in body):
                continue
            if _keeps_going(iter(body), exempt) or _calls_a_guard(iter(body), guards):
                continue
            bad.append((name, loop.lineno))
    return bad


def _after_refs(fn: ast.AST) -> list[tuple[ast.Call, str]]:
    """[(the ``after`` call, the bare name of the callback it re-arms)] in ``fn``'s own body."""
    out = []
    for c in _walk_no_defs(fn):
        if isinstance(c, ast.Call) and _call_name(c) == "after" and len(c.args) >= 2:
            cb = c.args[1]
            if isinstance(cb, ast.Lambda) and isinstance(cb.body, ast.Call):
                cb = cb.body.func
            key = (cb.attr if isinstance(cb, ast.Attribute)
                   else cb.id if isinstance(cb, ast.Name) else "")
            if key:
                out.append((c, key))
    return out


def _reaches_itself(f: ast.AST, edges: dict) -> bool:
    """Whether following ``edges`` (function -> the functions it re-arms) from ``f`` comes back to ``f``."""
    seen, todo = set(), list(edges[f])
    while todo:
        g = todo.pop()
        if g is f:
            return True
        if g not in seen:
            seen.add(g)
            todo.extend(edges[g])
    return False


def after_chains_unguarded(source: str, exempt: bool = False) -> list[tuple[str, int]]:
    """[(QUALIFIED function, line)] of every function that re-arms itself through a Tk ``after`` (directly, or
    through a chain of such functions in the same file) and does not call the guard (nor, in an ``exempt``
    package only, hold a keep-going ``except Exception``). Re-arming in a ``finally`` is NOT a guard: the
    chain survives, but Tk prints a traceback per failed tick and nothing says ``failing``."""
    tree = ast.parse(source)
    qual = _qualified_names(tree)
    by_bare: dict[str, list[ast.AST]] = {}
    for f in qual:
        by_bare.setdefault(f.name, []).append(f)
    edges = {f: {t for _c, k in _after_refs(f) for t in by_bare.get(k, [])} for f in qual}

    bad = []
    held = _self_guards(tree)
    for f, name in qual.items():
        if not edges[f] or not _reaches_itself(f, edges):
            continue
        own = list(_walk_no_defs(f))
        if _calls_a_guard(iter(own), _bound_guards(f) | held) or _keeps_going(iter(own), exempt):
            continue
        bad.append((name, f.lineno))
    return bad


def _scan_c(root: Path = ROOT) -> tuple[int, int, list[str], set[tuple[str, str]]]:
    """(sleeping loops seen, after chains seen, findings, allow-list entries used)."""
    loops = chains = 0
    bad: list[str] = []
    used: set[tuple[str, str]] = set()
    for path in source_files(root):
        text = path.read_text(encoding="utf-8")
        if not any(w in text for w in ("while", "after(")):
            continue
        rel = path.relative_to(root).as_posix()
        ex = _is_exempt(rel)
        for kind, found, allow in (("while loop", sleeping_loops_unguarded(text, ex), LOOP_ALLOW),
                                   ("Tk after chain", after_chains_unguarded(text, ex), AFTER_ALLOW)):
            for func, line in found:
                if (rel, func) in allow:
                    used.add((rel, func))
                else:
                    bad.append(f"{rel}:{line} {kind} in {func}()")
        loops += _count_sleeping_loops(text)
        chains += _count_after_chains(text)
    return loops, chains, bad, used


def _count_sleeping_loops(source: str) -> int:
    tree = ast.parse(source)
    scopes = [tree, *_qualified_names(tree)]
    return sum(1 for s in scopes for n in _walk_no_defs(s) if isinstance(n, ast.While)
               and any(isinstance(m, ast.Call) and _is_wait(m) for m in _walk_no_defs(n)))


def _count_after_chains(source: str) -> int:
    return sum(1 for n in ast.walk(ast.parse(source))
               if isinstance(n, ast.Call) and _call_name(n) == "after" and len(n.args) >= 2)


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
    assert ("python/composebus/composebus/peer/link.py", "NewLink._run") not in THREAD_ALLOW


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
    assert ("python/composebus/composebus/peer/hub.py", "PeerHub._accept_loop") in THREAD_ALLOW
    rel = "python/composebus/composebus/peer/hub.py"
    (tmp_path / "python/composebus/composebus/peer").mkdir(parents=True)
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


def test_scan_c_flags_a_sleeping_loop_on_any_thread_and_lets_a_guarded_one_through():
    planted = (
        "import time, asyncio, queue\n"
        "from composeio.source_bus import guarded_tick, park\n"
        "def bare(stop):\n"
        "    while not stop.wait(1):\n"
        "        work()\n"
        "def main_thread_sleep():\n"
        "    while True:\n"
        "        time.sleep(3)\n"
        "        work()\n"
        "async def coroutine():\n"
        "    while True:\n"
        "        await asyncio.sleep(1)\n"
        "        work()\n"
        "def queue_get(q):\n"
        "    while True:\n"
        "        q.get(timeout=1.0)\n"
        "def queue_get_positional(q):\n"
        "    while True:\n"
        "        q.get(True, 1.0)\n"
        "class K:\n"
        "    def method(self):\n"
        "        while self.go:\n"
        "            time.sleep(1)\n"
        "    def nested(self):\n"
        "        def inner():\n"
        "            while True:\n"
        "                time.sleep(1)\n"
        "        return inner\n"
        "while True:\n"
        "    time.sleep(9)\n"
        # --- the ones that must NOT be reported
        "def keeps_going(stop):\n"
        "    while not stop.wait(1):\n"
        "        try:\n"
        "            work()\n"
        "        except Exception:\n"
        "            pass\n"
        "def guarded(stop):\n"
        "    tick = guarded_tick(work, name='x')\n"
        "    while not stop.wait(1):\n"
        "        tick()\n"
        "def parked(stop):\n"
        "    while True:\n"
        "        park(stop, on_tick=work, name='x', bus=None)\n"
        "        time.sleep(1)\n"
        "def narrow(stop):\n"                                   # narrow except: flagged below
        "    while not stop.wait(1):\n"
        "        try:\n"
        "            work()\n"
        "        except OSError:\n"
        "            pass\n"
        "def no_wait():\n"
        "    while stack:\n"
        "        d.get('k', None)\n"                               # dict.get, not a queue wait
        "        stack.pop()\n"
        "def not_bound(stop):\n"
        "    while not stop.wait(1):\n"
        "        tick()\n"                                         # a name no guard was bound to
    )
    flagged = ["bare", "main_thread_sleep", "coroutine", "queue_get", "queue_get_positional", "K.method",
               "K.nested.inner", "<module>", "narrow", "not_bound"]
    # outside the exempt packages a hand-copied keep-going try/except is NOT handled (it is flagged) ...
    assert sorted(f for f, _line in sleeping_loops_unguarded(planted)) == sorted(flagged + ["keeps_going"])
    # ... and inside one of them (it holds the guard's own single try/except) it is
    assert sorted(f for f, _line in sleeping_loops_unguarded(planted, exempt=True)) == sorted(flagged)


def test_scan_c_counts_a_hand_copied_try_only_inside_the_three_exempt_packages(tmp_path):
    """Through the REAL ``_scan_c``: the same hand-copied loop is flagged in services/ and passes in each exempt
    package, so the scan enforces what [CXC-SOB-TICK-SURVIVES] says (the guard is not copied by hand)."""
    copy = ("import time\n"
            "def tick(work, stop):\n"
            "    while not stop.wait(1):\n"
            "        try:\n"
            "            work()\n"
            "        except Exception:\n"
            "            pass\n")
    for rel, expect_bad in (("services/x/loop.py", True), ("python/composeio/loop.py", True),
                            ("python/composebus/composebus/loop.py", False),
                            ("python/compose_plugins/compose_plugins/loop.py", False),
                            ("services/service_hub/loop.py", False)):
        root = tmp_path / rel.replace("/", "_")
        (root / rel).parent.mkdir(parents=True)
        (root / rel).write_text(copy, encoding="utf-8")
        _l, _c, bad, _u = _scan_c(root)
        assert bool(bad) is expect_bad, (rel, bad)


def test_scan_c_flags_a_tk_after_chain_unless_it_calls_the_guard():
    planted = (
        "class W:\n"
        "    def bare(self):\n"
        "        self.draw()\n"
        "        self.after(100, self.bare)\n"                      # the body can end the chain
        "    def through_a_lambda(self):\n"
        "        self.draw()\n"
        "        self.after(100, lambda: self.through_a_lambda())\n"
        "    def ping(self):\n"
        "        self.after(100, self.pong)\n"                      # a two-function cycle
        "    def pong(self):\n"
        "        self.draw()\n"
        "        self.after(100, self.ping)\n"
        "    def finally_re_arms(self):\n"                      # survives, but nothing says `failing`
        "        try:\n"
        "            self.draw()\n"
        "        finally:\n"
        "            self.after(100, self.finally_re_arms)\n"
        "    def guarded(self):\n"
        "        guarded_tick(self.draw, name='w')()\n"
        "        self.after(100, self.guarded)\n"
        "    def held_guard_in_a_finally(self):\n"            # the real admin shape
        "        try:\n"
        "            self._g()\n"
        "        finally:\n"
        "            self.after(100, self.held_guard_in_a_finally)\n"
        "    def __init__(self):\n"
        "        self._g = guarded_tick(self.draw, name='w')\n"
        "    def keeps_going(self):\n"
        "        try:\n"
        "            self.draw()\n"
        "        except Exception:\n"
        "            pass\n"
        "        self.after(100, self.keeps_going)\n"
        "    def once(self):\n"
        "        self.after(100, self.draw)\n"                      # not a chain: draw does not re-arm
    )
    # a hand-copied keep-going except and a re-arm in a finally are not guards (the real tree's shape of the
    # last one, a guard held on self and called in the body, IS: `held_guard_in_a_finally`)
    assert sorted(f for f, _line in after_chains_unguarded(planted)) == [
        "W.bare", "W.finally_re_arms", "W.keeps_going", "W.ping", "W.pong", "W.through_a_lambda"]
    assert sorted(f for f, _line in after_chains_unguarded(planted, exempt=True)) == [
        "W.bare", "W.finally_re_arms", "W.ping", "W.pong", "W.through_a_lambda"]


_PLANT_UNGUARDED = (
    "import threading, time\n"
    "def tick_forever(work):\n"
    "    while True:\n"
    "        work()\n"
    "        time.sleep(1.0)\n"
)
_PLANT_GUARDED = (
    "import threading, time\n"
    "from composeio.source_bus import guarded_tick\n"
    "def tick_forever(work):\n"
    "    tick = guarded_tick(work, name='planted')\n"
    "    while True:\n"
    "        tick()\n"
    "        time.sleep(1.0)\n"
)


def test_scan_c_goes_red_on_a_planted_unguarded_sleeping_loop_and_green_when_it_is_guarded(tmp_path):
    """The scan must be able to FAIL: the same module read three times through the REAL scan function
    (``_scan_c`` with a root), first unguarded (red), then guarded (green), then on the allow-list."""
    rel = "services/planted_service/loop.py"
    (tmp_path / "services/planted_service").mkdir(parents=True)
    plant = tmp_path / rel

    plant.write_text(_PLANT_UNGUARDED, encoding="utf-8")
    loops, _chains, bad, used = _scan_c(tmp_path)
    assert loops == 1 and used == set()
    assert len(bad) == 1 and rel in bad[0] and "tick_forever" in bad[0], bad            # RED

    plant.write_text(_PLANT_GUARDED, encoding="utf-8")
    loops, _chains, bad, used = _scan_c(tmp_path)
    assert loops == 1 and bad == [] and used == set(), (bad, used)                       # GREEN

    plant.write_text(_PLANT_UNGUARDED, encoding="utf-8")
    LOOP_ALLOW[(rel, "tick_forever")] = "planted for this test"
    try:
        _loops, _chains, bad, used = _scan_c(tmp_path)
        assert bad == [] and used == {(rel, "tick_forever")}
    finally:
        del LOOP_ALLOW[(rel, "tick_forever")]
    assert (rel, "tick_forever") not in LOOP_ALLOW


def test_the_scans_read_the_real_tree():
    """A positive control: a scan that finds nothing because it walks nothing would also be green."""
    files = list(source_files())
    assert len(files) > 300, f"only {len(files)} source files found under {ROOT}"
    seen, _bad = _scan_a()
    assert seen >= 15, f"scan (a) saw only {seen} park(on_tick=) calls"
    targets, unresolved, _bad_b, _used = _scan_b()
    assert targets >= 40, f"scan (b) saw only {targets} thread targets"
    assert unresolved < targets
    loops, chains, _bad_c, _used_c = _scan_c()
    assert loops >= 40, f"scan (c) saw only {loops} sleeping `while` loops"
    assert chains >= 6, f"scan (c) saw only {chains} Tk after() calls"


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


def test_every_sleeping_loop_reaches_the_guard_or_is_on_the_allow_list():
    """[CXC-SOB-TICK-SURVIVES]: every ``while`` loop that sleeps or waits, on any thread, reaches the
    guard or is on the allow-list with a reason; so is every Tk ``after`` chain."""
    _loops, _chains, bad, used = _scan_c()
    assert not bad, (
        "a `while` loop that sleeps or waits (or a Tk `after` chain) that reaches no guard: one exception "
        "ends it silently. Run its tick through source_bus.guarded_tick / park / start_tick_thread, or "
        "(only with a reason) add it to LOOP_ALLOW / AFTER_ALLOW in this file:\n  " + "\n  ".join(bad))
    stale = sorted((set(LOOP_ALLOW) | set(AFTER_ALLOW)) - used)
    assert not stale, f"allow-list entries that no longer match any loop (remove them): {stale}"
