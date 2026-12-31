"""Structural guard for the tests of request and reply: no comparison of a clock's reading with a
margin of time, and no short wait whose outcome is asserted, in the SHAPES LISTED BELOW, except
in the helpers approved for it.

A test that sets a scene up by real time and then compares a reading with a margin
(``t0 < d - timedelta(milliseconds=100)``, ``took < 1.0``) fails on a loaded machine for a reason
that is not the property it tests. The classes (see ``reqrep_helpers``): A, judge by the order the
test observed, ``Trials``; B, the host's clock is the test's (``host.wall``); C, a liveness limit
of ``LIVENESS_S`` or more; P, promptness, by order (``future.done()`` right after the call) or
``bounded_by_control`` with a neutral control measured in the same test, one that does not call the
operation timed (and ``inside_hold`` for "did not wait out the hold"); R, ``at_least`` and
``same_cost``. The guard checks none of this: it names the shapes below.

It parses every ``test_reqrep_*.py`` and ``reqrep_helpers.py``: every function and method, and the
statements of the module and of class bodies outside them. It names, as file:line:

1. A comparison (``< <= > >=``) of a READING with a MARGIN. A reading is a call of ``monotonic``,
   ``perf_counter``, ``time``, the ``_ns`` forms (in nanoseconds), ``utc_now`` or ``datetime.now``,
   called through ``time.``, through any name ``import time as ...`` binds, or as a bare name
   (``from time import monotonic as mono`` included); a call of a function of the same file that
   returns one; and what carries one: arithmetic on it (``-``, ``to_ms``, ``.total_seconds()``,
   ``max``/``min``/``sum``, ``sorted``), a name assigned one (``=``, ``+=``, ``:=``), and an element of
   a container that was given one, followed by its key or index (``x[k] = t``, ``x.append(t)``,
   ``x.attr = t``, a tuple or list literal): ``r["n"]`` is not a reading when only ``r["t"]`` was
   given one. Multiplying or dividing a reading by a number scales it (``* 1000`` is milliseconds,
   ``_ns`` nanoseconds), and the margin is judged in that unit. A margin is a number other than 0
   below LIVENESS_S (in the reading's unit), a name bound to such a number by a plain assignment
   among the module's own statements (``CEILING = 1.0``), an expression of numbers and such names
   (``LIVENESS_S / 100``), a
   ``timedelta`` of constants totalling under LIVENESS_S seconds (``minutes=5`` is not; one with an
   argument that is not a constant is), or a name the guard cannot follow that is named like one
   (``limit``, ``timeout``, ``_s``...). A bare ``LONG``, ``BOUND`` or ``LIVENESS_S`` is a liveness
   limit. A reading against a reading of the same unit (``t1 < d``) is an order, not a margin;
   against one of another unit (``many <= 5 * few``) it is a ratio of timings, and is named.
2. A WAIT WITH A SHORT LIMIT whose outcome decides the test: ``.result(x)`` or ``.exception(x)``
   anywhere (it raises when ``x`` passes); ``.wait(x)``, ``wait_for(pred, x)`` or ``.wait_for(pred, x)``
   inside an ``assert`` (not under ``not``), or assigned to a name a later ``assert`` holds; and
   ``.join(x)`` of a name a later ``assert`` holds (``assert not th.is_alive()``). ``x`` is a margin
   as above, in seconds.

The approved helpers, by file (``APPROVED``), are the only places either shape may stand, with
nine exceptions (``EXEMPT``): nine places in the family keep their earlier fixed margins, because
the control tried for each shared the path it had to bound and so could not bound it. They stay
exempt until each has its own control, one that uses neither the dispatch thread nor the child
writer. Those nine places, by file, test name and text (not line number), are the only ones; a
tenth, or one removed while its margin stays, fails
``test_the_exemptions_are_exactly_the_nine``.

NOT SEEN (a shape here passes the guard; the tests were read for them instead; those marked
[probe] were run through ``violations``, and pass):
- a ``sleep`` that a later assertion relies on (the tests wait for the state, ``wait_for``);
- a reading carried through a name bound by a ``for`` loop, a ``with``, a comprehension's own
  variable, a function's parameter, or an attribute of another object set in another function;
- a reading made by a call the guard does not know (a test's fake ``Clock``, ``desk.pm.wall()``,
  ``timed_publish``'s stamps unless returned by a function of the same file);
- a clock bound to a name without a call (``c = time.monotonic``) [probe], and an aliased
  ``timedelta`` (``from datetime import timedelta as td``) [probe];
- a margin passed into a helper (``inside_hold(took, 1.0)``, ``bounded_by_control(.., 0.01)``),
  a margin built by a call (``float('1')`` [probe], ``min(a, 1.0)`` on the margin side), or a
  margin of a name bound in another file;
- a margin of a name bound otherwise than by a plain module-level assignment: inside a function
  (``ceiling = 1.0``), in a class body (``K.CEILING``), by an annotated assignment
  (``CEILING: float = 1.0``) or a tuple assignment (``CEILING, X = 1.0, 2``) [probe, all four];
- a wait other than those in 2 (``queue.get(timeout=1)``, ``select``, ``sock.settimeout``); a wait
  in 2 whose outcome is asserted through another name or in another function; one in an ``if``
  test (``if not ev.wait(0.5): raise ...``), in an annotated assignment (``ok: bool = ev.wait(0.5)``),
  inside a boolean expression (``ok = f and ev.wait(0.5)``), and the join of an attribute
  (``host.th.join(1)`` then ``assert not host.th.is_alive()``) [probe, all four].

NAMED THOUGH NO LOAD CAN FAIL THEM [probe]: a short wait expected to time out
(``with pytest.raises(TimeoutError): f.result(0.5)``), and a stored short wait asserted false
(``ok = ev.wait(0.5)`` then ``assert not ok``). No test of the family holds either today; one that
did would fail this guard for a wait that cannot break under load.
"""
from __future__ import annotations

import ast
import operator
import re
from pathlib import Path

import pytest

from reqrep_helpers import LIVENESS_S, LONG

HERE = Path(__file__).parent
#: the helpers that may hold such a comparison, by the file that defines them: those of
#: reqrep_helpers.py, and ``until`` of test_reqrep_lateness_close_and_accounting.py, which spins
#: until a time and asserts nothing. A function of the same name in another file is scanned.
APPROVED = {
    "reqrep_helpers.py": frozenset({"inside_hold", "at_least", "same_cost", "within_s",
                                    "bounded_by_control", "control_s"}),
    "test_reqrep_lateness_close_and_accounting.py": frozenset({"until"}),
}
#: the nine places that keep a fixed margin (file, test or helper, text of the finding): each is
#: exempt until it has a control that does not share the path it bounds.
EXEMPT = {
    ("test_reqrep_children.py", "check_owner_message_bounds", "time.monotonic() - start < 1.0 + 1.0"),
    ("test_reqrep_children.py", "test_owner_failure_is_failed_taken_child", "time.monotonic() - start < 1.0 + 1.0"),
    ("test_reqrep_children.py", "test_one_dispatch_thread", "timed['i-busy'][2] < 1.0"),
    ("test_reqrep_children.py", "check_down_at_once", "time.monotonic() - start < 1.0"),
    ("test_reqrep_core.py", "check_owner_failure", "time.monotonic() - start < 1.0 + 0.5"),
    ("test_reqrep_endings_limits_and_lateness.py", "test_a_request_after_close_is_not_delivered_at_once",
     "host.request('harness:a', VERB, {}, request_id='after', deadline=utc_now() + timedelta(seconds=30)).result(1) (a wait of 1 s, asserted)"),
    ("test_reqrep_endings_limits_and_lateness.py", "test_a_request_after_close_is_not_delivered_at_once",
     "time.monotonic() - t < 1.0"),
    ("test_reqrep_status_teller.py", "test_an_answer_is_not_delayed_by_a_hook_that_holds_a_childs_degraded",
     "wait_for(lambda: desk.pm.status('owner') == 'running', 3) (a wait of 3 s, asserted)"),
    ("test_reqrep_status_teller.py", "test_an_answer_is_not_delayed_by_a_hook_that_holds_a_childs_degraded",
     "took < 2"),
}
ANY = "*"                       # an element of a container whose key the guard does not know
READINGS = {"monotonic": 1.0, "perf_counter": 1.0, "time": 1.0, "utc_now": 1.0,
            "monotonic_ns": 1e9, "perf_counter_ns": 1e9, "time_ns": 1e9}
ARITHMETIC = {"to_ms", "abs", "float", "int", "round", "total_seconds", "timestamp"}
REDUCING = {"max", "min", "sum"}
SHAPING = {"sorted", "list", "tuple", "reversed"}
FILLING = {"append", "add", "insert", "extend", "__setitem__"}
LIMITS = {"LONG", "BOUND", "LIVENESS_S"}
KNOWN = {"LIVENESS_S": LIVENESS_S, "LONG": LONG}
MARGIN_NAME = re.compile(r"limit|margin|bound|slack|within|timeout|tolerance|budget|secs|seconds|_ms$|_s$")
ORDERING = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)
FOLD = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv}
TIMEDELTA_S = {"weeks": 604800.0, "days": 86400.0, "hours": 3600.0, "minutes": 60.0, "seconds": 1.0,
               "milliseconds": 1e-3, "microseconds": 1e-6}
MAX_PATH = 4                    # a container nested deeper than this is followed no further


def _merge(into: dict, paths: dict) -> bool:
    grew = False
    for path, scale in paths.items():
        if len(path) <= MAX_PATH and scale > into.get(path, 0.0):
            into[path], grew = scale, True
    return grew


def _key(node: ast.AST):
    return node.value if isinstance(node, ast.Constant) else ANY


def _strip(paths: dict, key) -> dict:
    """The paths of ``x[key]`` given those of ``x``: a whole reading stays one (its subscript is
    taken as a reading), an element given one under ``key`` (or under a key not known) becomes one."""
    out: dict = {}
    for path, scale in paths.items():
        if path == ():
            _merge(out, {(): scale})
        elif path[0] == ANY or key == ANY or path[0] == key:
            _merge(out, {path[1:]: scale})
    return out


def _prefixed(paths: dict, key) -> dict:
    return {(key, *path): scale for path, scale in paths.items()}


def _number(node: ast.AST, consts: dict):
    """The value of a number, a name bound to one, or arithmetic of those; None otherwise."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) \
            and not isinstance(node.value, bool):
        return float(node.value)
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        value = _number(node.operand, consts)
        return None if value is None else -value
    if isinstance(node, ast.BinOp) and type(node.op) in FOLD:
        left, right = _number(node.left, consts), _number(node.right, consts)
        divides = isinstance(node.op, (ast.Div, ast.FloorDiv))
        if left is not None and right is not None and not (divides and right == 0):
            return FOLD[type(node.op)](left, right)
    return None


def _small(node: ast.AST, limit: float, consts: dict) -> bool:
    if isinstance(node, ast.Name) and node.id in LIMITS:
        return False                                           # a liveness limit by name
    value = _number(node, consts)
    return value is not None and 0 < abs(value) < limit


def _timedelta_margin(node: ast.Call, consts: dict) -> bool:
    """A ``timedelta(...)`` of less than LIVENESS_S seconds; one the guard cannot add up is one."""
    total = 0.0
    parts = [("days", a) for a in node.args[:1]] + [("seconds", a) for a in node.args[1:2]]
    parts += [(kw.arg, kw.value) for kw in node.keywords]
    for unit, value in parts:
        number = _number(value, consts)
        if number is None or unit not in TIMEDELTA_S:
            return True
        total += number * TIMEDELTA_S[unit]
    return 0 < total < LIVENESS_S


def _call_name(node: ast.Call) -> str:
    func = node.func
    return func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")


class Module:
    """What one file says about clocks: the names that read one, the functions that return one, and
    the names bound to a number."""

    def __init__(self, tree: ast.Module):
        self.clocks = dict(READINGS)              # bare names that read a clock, with their unit
        self.modules = {"time"}                   # names the time module is bound to
        self.consts = dict(KNOWN)
        self.returns: dict = {}
        for node in ast.walk(tree):
            self._import(node)
        for node in tree.body:
            self._constant(node, self.consts)
        self._returning(tree)

    def _import(self, node: ast.AST) -> None:
        if isinstance(node, ast.Import):
            self.modules |= {a.asname for a in node.names if a.name == "time" and a.asname}
        elif isinstance(node, ast.ImportFrom) and node.module == "time":
            self.clocks.update({a.asname or a.name: READINGS[a.name] for a in node.names
                                if a.name in READINGS})

    @staticmethod
    def _constant(node: ast.AST, consts: dict) -> None:
        if isinstance(node, ast.Assign):
            value = _number(node.value, consts)
            names = [t.id for t in node.targets if isinstance(t, ast.Name) and t.id not in LIMITS]
            if value is not None:
                consts.update(dict.fromkeys(names, value))

    def _returning(self, tree: ast.Module) -> None:
        grew = True
        while grew:
            grew = False
            for fn in functions(tree):
                env = self.env(fn)
                scales = [self.paths(r.value, env).get(()) for r in ast.walk(fn)
                          if isinstance(r, ast.Return) and r.value is not None]
                best = max([s for s in scales if s] or [0.0])
                if best > self.returns.get(fn.name, 0.0):
                    self.returns[fn.name], grew = best, True

    # ---- what carries a reading ------------------------------------------------------------ #
    def reading_call(self, node: ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute):
            if func.attr == "now":                             # datetime.now(...)
                return 1.0
            if isinstance(func.value, ast.Name) and func.value.id in self.modules:
                return READINGS.get(func.attr)
            return None
        if isinstance(func, ast.Name):
            return self.clocks.get(func.id) or self.returns.get(func.id)
        return None

    def paths(self, node: ast.AST, env: dict) -> dict:
        """{path: unit} of the readings ``node`` holds; path () is ``node`` itself."""
        method = getattr(self, "_p_" + type(node).__name__, None)
        return method(node, env) if method is not None else {}

    def _p_Name(self, node, env):
        return dict(env.get(node.id, {}))

    def _p_Call(self, node, env):
        scale = self.reading_call(node)
        if scale:
            return {(): scale}
        name, args = _call_name(node), [*node.args, *(k.value for k in node.keywords)]
        if isinstance(node.func, ast.Attribute):
            args.append(node.func.value)
        if name in SHAPING and node.args:
            return self.paths(node.args[0], env)
        whole = [s for a in args for p, s in self.paths(a, env).items()
                 if p == () or (name in REDUCING and p[:1] == (ANY,))]
        return {(): max(whole)} if whole and name in ARITHMETIC | REDUCING else {}

    def _p_Subscript(self, node, env):
        return _strip(self.paths(node.value, env), _key(node.slice))

    def _p_Attribute(self, node, env):
        return _strip(self.paths(node.value, env), "." + node.attr)

    def _p_BinOp(self, node, env):
        left, right = self.paths(node.left, env).get(()), self.paths(node.right, env).get(())
        factor = _number(node.right, self.consts)
        if isinstance(node.op, (ast.Mult, ast.Div)) and left and factor:
            return {(): left * factor if isinstance(node.op, ast.Mult) else left / factor}
        factor = _number(node.left, self.consts)
        if isinstance(node.op, ast.Mult) and right and factor:
            return {(): right * factor}
        scales = [s for s in (left, right) if s]
        return {(): max(scales)} if scales else {}

    def _p_UnaryOp(self, node, env):
        return self.paths(node.operand, env)

    def _p_IfExp(self, node, env):
        out = self.paths(node.body, env)
        _merge(out, self.paths(node.orelse, env))
        return out

    def _p_Tuple(self, node, env):
        out: dict = {}
        for i, elt in enumerate(node.elts):
            _merge(out, _prefixed(self.paths(elt, env), i))
        return out

    _p_List = _p_Tuple

    def _p_ListComp(self, node, env):
        return _prefixed(self.paths(node.elt, env), ANY)

    _p_GeneratorExp = _p_SetComp = _p_ListComp

    def _p_Dict(self, node, env):
        out: dict = {}
        for key, value in zip(node.keys, node.values):
            if key is not None:
                _merge(out, _prefixed(self.paths(value, env), _key(key)))
        return out

    def _p_NamedExpr(self, node, env):
        return self.paths(node.value, env)

    _p_Starred = _p_NamedExpr

    # ---- where a reading goes -------------------------------------------------------------- #
    def env(self, fn: ast.AST) -> dict:
        """{name: {path: unit}}: the names of ``fn`` (and of what it holds) that carry a reading."""
        env: dict = {}
        grew = True
        while grew:
            grew = False
            for node in ast.walk(fn):
                for name, paths in self._binds(node, env):
                    grew = _merge(env.setdefault(name, {}), paths) or grew
        return env

    def _binds(self, node: ast.AST, env: dict):
        if isinstance(node, ast.Assign):
            paths = self.paths(node.value, env)
            return [b for t in node.targets for b in self._bind(t, paths)]
        if isinstance(node, (ast.AugAssign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            return self._bind(node.target, self.paths(node.value, env))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr in FILLING and node.args:
            return self._bind(node.func.value, self._filled(node, env))
        return []

    def _filled(self, node: ast.Call, env: dict) -> dict:
        """The paths ``x.append(v)`` (and add, insert, extend, __setitem__) gives ``x``."""
        attr, args = node.func.attr, node.args
        if attr == "__setitem__" and len(args) == 2:
            return _prefixed(self.paths(args[1], env), _key(args[0]))
        if attr == "extend":
            return {(ANY, *p[1:]): s for p, s in self.paths(args[0], env).items() if p}
        return _prefixed(self.paths(args[-1], env), ANY)

    def _bind(self, target: ast.AST, paths: dict) -> list:
        if not paths:
            return []
        if isinstance(target, ast.Name):
            return [(target.id, paths)]
        if isinstance(target, ast.Subscript):
            return self._bind(target.value, _prefixed(paths, _key(target.slice)))
        if isinstance(target, ast.Attribute):
            return self._bind(target.value, _prefixed(paths, "." + target.attr))
        if isinstance(target, (ast.Tuple, ast.List)):
            return [b for i, elt in enumerate(target.elts) for b in self._bind(elt, _strip(paths, i))]
        if isinstance(target, ast.Starred):
            return self._bind(target.value, paths)
        return []

    # ---- shape 1: a reading compared with a margin ---------------------------------------- #
    def margin(self, node: ast.AST, limit: float, env: dict) -> bool:
        if isinstance(node, ast.Name):
            return _small(node, limit, self.consts) or self._unfollowed(node, env)
        if _number(node, self.consts) is not None:
            return _small(node, limit, self.consts)
        if isinstance(node, ast.Call) and _call_name(node) == "timedelta":
            return _timedelta_margin(node, self.consts)
        if isinstance(node, ast.Subscript):
            return self.margin(node.value, limit, env)
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Mult, ast.Div)):
            return any(self.margin(side, limit, env) for side in (node.left, node.right)
                       if _number(side, self.consts) is None)        # a factor is a unit
        return any(self.margin(c, limit, env) for c in ast.iter_child_nodes(node)
                   if isinstance(c, ast.expr))

    def _unfollowed(self, node: ast.Name, env: dict) -> bool:
        """A name that is neither a reading nor a liveness limit, named like a margin."""
        return (() not in env.get(node.id, {}) and node.id not in LIMITS
                and MARGIN_NAME.search(node.id.lower()) is not None)

    def margin_compare(self, node: ast.Compare, env: dict) -> bool:
        if not any(isinstance(op, ORDERING) for op in node.ops):
            return False                                       # an equality is no margin
        operands = [node.left, *node.comparators]
        units = [s for s in (self.paths(o, env).get(()) for o in operands) if s]
        if not units:
            return False
        if len(units) > 1 and max(units) != min(units):
            return True                                        # a ratio of two timings
        return any(self.margin(o, LIVENESS_S * max(units), env) for o in operands)

    # ---- shape 2: a short wait whose outcome is asserted ---------------------------------- #
    def short_wait(self, node: ast.Call):
        """("raises" | "wait" | "join", the limit's node) of a wait with a short limit, or None."""
        name, kws = _call_name(node), {k.arg: k.value for k in node.keywords}
        kind = {"result": "raises", "exception": "raises", "wait": "wait", "join": "join",
                "wait_for": "wait"}.get(name)
        if kind is None or (name != "wait_for" and not isinstance(node.func, ast.Attribute)):
            return None
        at = 1 if name == "wait_for" else 0
        limit = node.args[at] if len(node.args) > at else kws.get("timeout")
        if limit is None or not _small(limit, LIVENESS_S, self.consts):
            return None
        return kind, limit


def functions(tree: ast.AST) -> "list[ast.AST]":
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


def outside_functions(tree: ast.Module) -> ast.Module:
    """The statements of the module and of its class bodies that are not in a function."""
    body: list = []

    def visit(stmts: list) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.ClassDef):
                visit(stmt.body)
            elif not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                body.append(stmt)
    visit(tree.body)
    return ast.Module(body=body, type_ignores=[])


def _asserted(fn: ast.AST) -> "tuple[set[int], list[ast.Assert]]":
    """(ids of the calls an assert holds positively, the asserts in line order)."""
    asserts = sorted((n for n in ast.walk(fn) if isinstance(n, ast.Assert)), key=lambda a: a.lineno)
    negated = {id(n.operand) for a in asserts for n in ast.walk(a.test)
               if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not)}
    held = {id(n) for a in asserts for n in ast.walk(a.test)
            if isinstance(n, ast.Call) and id(n) not in negated}
    return held, asserts


def _names_after(asserts: list, lineno: int) -> "set[str]":
    return {n.id for a in asserts if a.lineno > lineno for n in ast.walk(a.test) if isinstance(n, ast.Name)}


def _assigned(fn: ast.AST) -> dict:
    """{id of a call: the names an assignment of it binds}."""
    out: dict = {}
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            out[id(node.value)] = {n.id for t in node.targets for n in ast.walk(t) if isinstance(n, ast.Name)}
    return out


def _wait_decides(kind: str, call: ast.Call, held: set, after: set, bound: set) -> bool:
    if kind == "raises":
        return True
    if kind == "wait":
        return id(call) in held or bool(bound & after)
    base = call.func.value
    return isinstance(base, ast.Name) and base.id in after          # join, then an assert on it


def _short_waits(module: Module, fn: ast.AST) -> dict:
    held, asserts = _asserted(fn)
    assigned = _assigned(fn)
    found: dict = {}
    for node in ast.walk(fn):
        wait = module.short_wait(node) if isinstance(node, ast.Call) else None
        if wait is not None and _wait_decides(wait[0], node, held, _names_after(asserts, node.lineno),
                                              assigned.get(id(node), set())):
            found[node.lineno] = f"{ast.unparse(node)} (a wait of {ast.unparse(wait[1])} s, asserted)"
    return found


def _all(source: str, filename: str) -> "list[tuple[int, str, str]]":
    """(line, function name or None, text) of every finding outside the APPROVED helpers,
    exempted or not."""
    tree = ast.parse(source)
    module = Module(tree)
    approved = APPROVED.get(Path(filename).name, frozenset())
    found: "dict[int, tuple[str, str]]" = {}
    for fn in [*functions(tree), outside_functions(tree)]:
        if getattr(fn, "name", None) in approved:
            continue
        env = module.env(fn)
        here = {n.lineno: ast.unparse(n) for n in ast.walk(fn)
                if isinstance(n, ast.Compare) and module.margin_compare(n, env)}
        here.update(_short_waits(module, fn))
        found.update({k: (getattr(fn, "name", None), v) for k, v in here.items()})
    return [(k, *found[k]) for k in sorted(found)]


def _raw(source: str) -> "list[tuple[str, str]]":
    return [(name, text) for _, name, text in _all(source, "<raw>")]


def violations(source: str, filename: str = "<source>") -> "list[str]":
    """``file:line`` and the text of each finding of the two shapes, outside the helpers APPROVED
    for ``filename`` and the places EXEMPT."""
    return [f"{filename}:{k}: {text}" for k, name, text in _all(source, filename)
            if (Path(filename).name, name, text) not in EXEMPT]


def _scanned() -> "list[Path]":
    own = Path(__file__).name
    return sorted(p for p in HERE.glob("test_reqrep_*.py") if p.name != own) + [
        HERE / "reqrep_helpers.py"]


def test_no_reqrep_test_compares_a_clock_reading_with_a_margin():
    """The tests of request and reply hold neither shape of the module text outside the approved
    helpers (``APPROVED``): file:line of each is named."""
    found = [v for p in _scanned() for v in violations(p.read_text(), p.name)]
    assert not found, "a clock reading is compared with a margin of time:\n  " + "\n  ".join(found)


PLANTED = '''
import time
import time as clock_module
from time import monotonic as mono
from datetime import timedelta
from reqrep_helpers import LIVENESS_S

CEILING = 1.0
t_mod = time.monotonic()
assert time.monotonic() - t_mod < 1.0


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


def test_planted_milliseconds():
    t = time.monotonic()
    assert (time.monotonic() - t) * 1000 < 500


def test_planted_nanoseconds():
    s = time.monotonic_ns()
    assert time.monotonic_ns() - s < 1_000_000_000


def test_planted_aliased_clocks():
    s, u = mono(), clock_module.perf_counter()
    assert mono() - s < 1.0
    assert clock_module.perf_counter() - u < 2.0


def test_planted_constant_and_expression():
    t = time.monotonic()
    assert time.monotonic() - t < CEILING
    assert time.monotonic() - t < LIVENESS_S / 100


def test_planted_ratio(many_of, few_of):
    many, few = took_of_something(), took_of_something()
    assert many <= 5 * few


def test_planted_sorted_took():
    t = time.monotonic()
    took = [time.monotonic() - t]
    assert sorted(took)[0] < 1.0


def test_planted_short_waits(f, ev, th):
    assert f.result(0.5)
    assert ev.wait(0.5)
    ok = ev.wait(0.25)
    assert ok
    th.join(1)
    assert not th.is_alive()


def inside_hold(t):
    assert time.monotonic() - t < 2.5          # an approved name, outside reqrep_helpers.py
'''

PLANTED_LINES = {
    "assert time.monotonic() - t_mod < 1.0", "assert time.monotonic() - t < 1.0",
    "assert took <= 1.0 + 0.5", "assert t0 < d - timedelta(milliseconds=100)",
    "while time.monotonic() - t < limit:", "assert took_of_something() < 3",
    "assert (time.monotonic() - t) * 1000 < 500", "assert time.monotonic_ns() - s < 1_000_000_000",
    "assert mono() - s < 1.0", "assert clock_module.perf_counter() - u < 2.0",
    "assert time.monotonic() - t < CEILING", "assert time.monotonic() - t < LIVENESS_S / 100",
    "assert sorted(took)[0] < 1.0", "assert many <= 5 * few", "assert f.result(0.5)", "assert ev.wait(0.5)",
    "ok = ev.wait(0.25)", "th.join(1)",
    "assert time.monotonic() - t < 2.5          # an approved name, outside reqrep_helpers.py",
}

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


def test_a_liveness_limit_is_not_a_margin(f, th):
    t = time.monotonic()
    assert time.monotonic() - t < 120
    assert time.monotonic() - t < LONG
    assert time.monotonic() - t < 2 * LIVENESS_S
    assert f.result(LIVENESS_S) and f.result(0)
    th.join(LONG)
    assert not th.is_alive()


def test_a_count_is_not_a_clock(rows):
    assert len(rows) < 3


def test_a_long_timedelta_is_not_a_margin(d):
    assert utc_now() < d + timedelta(minutes=5)
    assert utc_now() < d + timedelta(hours=1, seconds=1)


def test_a_count_beside_a_stamp_is_not_a_reading(rows, r):
    rows.append((time.monotonic(), 2))
    assert rows[0][1] < 3
    t = time.monotonic()
    r["t"] = t
    assert r["n"] < 3


def test_a_wait_whose_outcome_is_not_asserted(ev, th):
    assert not ev.wait(0.5)
    th.join(1)
    ev.wait(0.2)


def same_cost(t):
    assert time.monotonic() - t < 1.0          # approved in reqrep_helpers.py only: see below
'''


def test_the_guard_names_each_planted_margin():
    """Negative control: the scan above is not decoration. Each planted shape is found, by line;
    the approved helper's name in a file that is not reqrep_helpers.py is scanned too."""
    found = violations(PLANTED, "planted.py")
    lines = sorted(int(v.split(":")[1]) for v in found)
    want = [i + 1 for i, text in enumerate(PLANTED.splitlines()) if text.strip() in PLANTED_LINES]
    assert lines == want, (found, want)
    assert len(want) == len(PLANTED_LINES), "a planted line is not in the source"


def test_the_guard_passes_an_order_a_liveness_limit_and_what_is_no_reading():
    """The other half: what is not a margin is not named, and an approved helper is skipped where
    it is approved, and only there."""
    found = violations(CLEAN, "clean.py")
    assert [v.split(":", 2)[2].strip() for v in found] == ["time.monotonic() - t < 1.0"], found
    assert violations(CLEAN, "reqrep_helpers.py") == []


def test_the_exemptions_are_exactly_the_nine():
    """The exemption list is the nine places and no other, and each still stands: an entry whose
    margin is gone (or a tenth entry) turns this red, so an exemption cannot outlive its test."""
    standing = {(p.name, name, text) for p in _scanned() for name, text in _raw(p.read_text())}
    assert len(EXEMPT) == 9, sorted(EXEMPT)
    assert EXEMPT == standing & EXEMPT, ("an exemption whose margin no longer stands", EXEMPT - standing)
    assert {t[:2] for t in EXEMPT} == {
        ("test_reqrep_children.py", "check_owner_message_bounds"),
        ("test_reqrep_children.py", "test_owner_failure_is_failed_taken_child"),
        ("test_reqrep_children.py", "test_one_dispatch_thread"),
        ("test_reqrep_children.py", "check_down_at_once"),
        ("test_reqrep_core.py", "check_owner_failure"),
        ("test_reqrep_endings_limits_and_lateness.py", "test_a_request_after_close_is_not_delivered_at_once"),
        ("test_reqrep_status_teller.py", "test_an_answer_is_not_delayed_by_a_hook_that_holds_a_childs_degraded"),
    }
    assert sorted(t[2][:30] for t in EXEMPT) == sorted([
        "time.monotonic() - start < 1.0", "time.monotonic() - start < 1.0", "timed['i-busy'][2] < 1.0",
        "time.monotonic() - start < 1.0", "time.monotonic() - start < 1.0",
        "host.request('harness:a', VERB", "time.monotonic() - t < 1.0",
        "wait_for(lambda: desk.pm.statu", "took < 2"])


@pytest.mark.parametrize("path", _scanned(), ids=lambda p: p.name)
def test_every_scanned_file_parses(path):
    ast.parse(path.read_text())
