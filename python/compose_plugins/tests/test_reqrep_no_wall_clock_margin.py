"""Structural guard for the tests of request and reply: no comparison of a clock's reading with a
margin of time, except in the helpers that are approved for it.

A test that sets a scene up by real time and then compares a reading with a margin
(``t0 < d - timedelta(milliseconds=100)``, ``took < 1.0``) fails on a loaded machine for a reason
that is not the property it tests. The classes (see ``reqrep_helpers``): A, judge by the order the
test observed, ``Trials``; B, the host's clock is the test's (``host.wall``); C, a liveness limit
of ``LIVENESS_S`` or more; P, ``inside_hold``; R, ``at_least`` and ``same_cost``. The helpers named
in ``APPROVED`` hold the only comparisons of that kind.

The guard parses every ``test_reqrep_*.py`` and ``reqrep_helpers.py`` and reports, as file:line, each
comparison that holds a reading of the real clock (``time.monotonic()``, ``time.perf_counter()``,
``time.time()``, ``utc_now()``, ``datetime.now()``, or a name or a call that carries one) and a
margin: a number other than 0 below ``LIVENESS_S``, a ``timedelta`` of less than ``LIVENESS_S``, or a
name that is not one of the liveness limits. A reading compared with another reading (``t1 < d``) is
an order, not a margin, and passes. What it does not see: a sleep that a later assertion relies on
(the tests wait for the state instead, ``wait_for``), and a margin held in a name it cannot follow.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from reqrep_helpers import LIVENESS_S

HERE = Path(__file__).parent
#: the helpers that may hold such a comparison: those of reqrep_helpers.py, and ``until`` of
#: test_reqrep_lateness_close_and_accounting.py, which spins until a time and asserts nothing
APPROVED = frozenset({"inside_hold", "at_least", "same_cost", "within_s", "Trials", "until"})
READINGS = {"monotonic", "perf_counter", "time", "monotonic_ns", "utc_now"}
ARITHMETIC = {"to_ms", "max", "min", "abs", "float", "int", "round", "sum", "total_seconds", "timestamp"}
LIMITS = {"LONG", "BOUND", "LIVENESS_S"}
MARGIN_NAME = re.compile(r"limit|margin|bound|slack|within|timeout|tolerance|budget|secs|seconds|_ms$|_s$")
ORDERING = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)


def _is_reading_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute):
        if func.attr == "now":                                 # datetime.now(...)
            return True
        return func.attr in READINGS and isinstance(func.value, ast.Name) and func.value.id == "time"
    return isinstance(func, ast.Name) and func.id in READINGS


def _names_in(node: ast.AST) -> "set[str]":
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _targets(node: ast.AST) -> "list[str]":
    """The names an assignment, or an ``x.append(...)`` / ``x[k] = ...``, puts a value into."""
    out = []
    for t in getattr(node, "targets", None) or [getattr(node, "target", None)]:
        base = t
        while isinstance(base, (ast.Subscript, ast.Attribute)):
            base = base.value
        out += [n.id for n in ast.walk(base) if isinstance(n, ast.Name)] if base is not None else []
    return out


def _carries_call(node: ast.Call, tainted: "set[str]", returns: "set[str]") -> bool:
    """A call carries a reading when it is one, calls a function of the module that returns one, or
    is arithmetic on one (``to_ms``, ``max``, ``.total_seconds()``): not any other call."""
    func = node.func
    if _is_reading_call(node):
        return True
    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
    if name in returns and isinstance(func, ast.Name):
        return True
    args = [*node.args, *(k.value for k in node.keywords)]
    if isinstance(func, ast.Attribute) and name in ARITHMETIC:
        args.append(func.value)
    return name in ARITHMETIC and any(_carries(a, tainted, returns) for a in args)


def _carries(node: ast.AST, tainted: "set[str]", returns: "set[str]") -> bool:
    """Whether ``node`` is a reading of the clock: a call of one, a name that carries one, or
    arithmetic, a subscript, a tuple or a conditional of those. A future, a count or a result of
    some other call is not."""
    if isinstance(node, ast.Name):
        return node.id in tainted
    if isinstance(node, ast.Call):
        return _carries_call(node, tainted, returns)
    if isinstance(node, (ast.Subscript, ast.Attribute)):
        return _carries(node.value, tainted, returns)
    if isinstance(node, (ast.BinOp, ast.UnaryOp, ast.Tuple, ast.List, ast.IfExp, ast.Starred)):
        return any(_carries(c, tainted, returns) for c in ast.iter_child_nodes(node)
                   if not isinstance(c, (ast.operator, ast.unaryop, ast.expr_context)))
    return False


def _taint(fn: ast.AST, returns: "set[str]") -> "set[str]":
    """The names of ``fn`` (and of what it holds) that carry a reading of the clock."""
    tainted: "set[str]" = set()
    grew = True
    while grew:
        grew = False
        for n in ast.walk(fn):
            value, names = None, []
            if isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                value, names = n.value, _targets(n)
            elif (isinstance(n, ast.Expr) and isinstance(n.value, ast.Call)
                  and isinstance(n.value.func, ast.Attribute)
                  and n.value.func.attr in {"append", "add", "__setitem__"}):
                value = ast.Tuple(elts=list(n.value.args), ctx=ast.Load())
                names = [x.id for x in ast.walk(n.value.func.value) if isinstance(x, ast.Name)]
            if value is not None and _carries(value, tainted, returns) and not set(names) <= tainted:
                tainted |= set(names)
                grew = True
    return tainted


def _functions(tree: ast.AST) -> "list[ast.AST]":
    """The functions that are not inside another function (a nested one sees its enclosing names)."""
    out: "list[ast.AST]" = []

    def visit(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.append(child)
            else:
                visit(child)
    visit(tree)
    return out


def _returning_readings(tree: ast.AST) -> "set[str]":
    """The functions of the module that return a reading (``took = clock() - start; return took``)."""
    returns: "set[str]" = set()
    grew = True
    while grew:
        grew = False
        for fn in _functions(tree):
            tainted = _taint(fn, returns)
            if fn.name not in returns and any(
                    isinstance(r, ast.Return) and r.value is not None
                    and _carries(r.value, tainted, returns) for r in ast.walk(fn)):
                returns.add(fn.name)
                grew = True
    return returns


def _small_number(node: ast.AST) -> bool:
    return (isinstance(node, ast.Constant) and isinstance(node.value, (int, float))
            and not isinstance(node.value, bool) and 0 < abs(node.value) < LIVENESS_S)


def _small_timedelta(node: ast.AST) -> bool:
    """A ``timedelta(...)`` of less than LIVENESS_S seconds (any ``milliseconds``, ``microseconds``)."""
    if not (isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", ""))
            == "timedelta"):
        return False
    for kw in node.keywords:
        value = kw.value.value if isinstance(kw.value, ast.Constant) else None
        if kw.arg != "seconds" or not isinstance(value, (int, float)) or value < LIVENESS_S:
            return True
    return any(_small_number(a) for a in node.args)


def _margin_in(node: ast.AST) -> bool:
    return any(_small_number(n) or _small_timedelta(n) for n in ast.walk(node))


def _unfollowed_name(node: ast.AST, tainted: "set[str]") -> bool:
    """A bare name that is neither a reading nor one of the liveness limits: a margin we cannot see."""
    return (isinstance(node, ast.Name) and node.id not in tainted and node.id not in LIMITS
            and MARGIN_NAME.search(node.id.lower()) is not None)


def _margin_compare(node: ast.Compare, tainted: "set[str]", returns: "set[str]") -> bool:
    if not any(isinstance(op, ORDERING) for op in node.ops):
        return False                                           # an equality is no margin
    operands = [node.left, *node.comparators]
    readings = [o for o in operands if _carries(o, tainted, returns)]
    if not readings:
        return False
    if any(_margin_in(o) for o in operands):
        return True
    return any(_unfollowed_name(o, tainted) for o in operands if o not in readings)


def violations(source: str, filename: str = "<source>") -> "list[str]":
    """``file:line`` and the text of each comparison of a reading with a margin, outside the
    helpers in APPROVED."""
    tree = ast.parse(source)
    returns = _returning_readings(tree)
    found: "dict[int, str]" = {}
    for fn in _functions(tree):
        if fn.name in APPROVED:
            continue
        tainted = _taint(fn, returns)
        for n in ast.walk(fn):
            if isinstance(n, ast.Compare) and _margin_compare(n, tainted, returns):
                found[n.lineno] = f"{filename}:{n.lineno}: {ast.unparse(n)}"
    return [found[k] for k in sorted(found)]


def _scanned() -> "list[Path]":
    own = Path(__file__).name
    return sorted(p for p in HERE.glob("test_reqrep_*.py") if p.name != own) + [
        HERE / "reqrep_helpers.py"]


def test_no_reqrep_test_compares_a_clock_reading_with_a_margin():
    """The tests of request and reply hold no comparison of a reading of the real clock with a
    margin outside the approved helpers (``APPROVED``): file:line of each is named."""
    found = [v for p in _scanned() for v in violations(p.read_text(), p.name)]
    assert not found, "a clock reading is compared with a margin of time:\n  " + "\n  ".join(found)


PLANTED = '''
import time
from datetime import timedelta
from reqrep_helpers import LIVENESS_S


def test_planted_elapsed_margin():
    t = time.monotonic()
    assert time.monotonic() - t < 1.0


def test_planted_took_margin():
    start = time.perf_counter()
    took = time.perf_counter() - start
    assert took <= 1.0 + 0.5


def test_planted_arrival_margin(d):
    t0 = utc_now()
    assert t0 < d - timedelta(milliseconds=100)


def test_planted_margin_in_a_name(limit):
    t = time.monotonic()
    while time.monotonic() - t < limit:
        pass


def test_planted_margin_through_a_helper_that_returns_a_reading():
    assert took_of_something() < 3


def took_of_something():
    s = time.monotonic()
    return time.monotonic() - s


def inside_hold(took, hold_s):
    assert took < 2.5
'''

CLEAN = '''
import time
from datetime import timedelta


def test_an_order_is_not_a_margin(d):
    t0, t1 = utc_now(), utc_now()
    assert t0 < t1
    assert t1 < d
    end = time.monotonic() + 30
    while time.monotonic() < end:
        pass


def test_a_liveness_limit_is_not_a_margin():
    t = time.monotonic()
    assert time.monotonic() - t < 120
    assert time.monotonic() - t < LONG


def test_a_count_is_not_a_clock(rows):
    assert len(rows) < 3
'''


def test_the_guard_names_each_planted_margin():
    """Negative control: the scan above is not decoration. Each planted margin is found, by
    line, and the approved helper in the same source is not."""
    found = violations(PLANTED, "planted.py")
    lines = sorted(int(v.split(":")[1]) for v in found)
    want = [i + 1 for i, text in enumerate(PLANTED.splitlines()) if text.strip() in {
        "assert time.monotonic() - t < 1.0", "assert took <= 1.0 + 0.5",
        "assert t0 < d - timedelta(milliseconds=100)", "while time.monotonic() - t < limit:",
        "assert took_of_something() < 3"}]
    assert lines == want, (found, want)
    assert not any("2.5" in v for v in found), found


def test_the_guard_passes_an_order_and_a_liveness_limit():
    assert violations(CLEAN, "clean.py") == []


@pytest.mark.parametrize("path", _scanned(), ids=lambda p: p.name)
def test_every_scanned_file_parses(path):
    ast.parse(path.read_text())
