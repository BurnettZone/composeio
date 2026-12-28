"""declare_command(..., keeps_value=False): a command whose values are handed to its subscribers,
after which the namespace holds no value (get_state reads None) and a subscriber that comes later
is given none of them (compose-plugins contract 0.7, request and reply,
REQ-REQREP-COMMAND-NAMESPACES: "never given to a subscriber that comes later";
SCEN-REQREP-SUBSCRIBER-AFTER-THE-ANSWER: "no name holds a value"). Not held here, and not true:
the bus's message_log, its last 1,000 messages, still holds the values."""
from __future__ import annotations

import ast
import inspect
import time
from pathlib import Path

import pytest

import composebus
from composebus.bus import ComposeIOBus
from composebus.namespace import Namespace, Scope
from composebus.peer import critical
from composebus.transport_local import LocalTransport


def check_handed_on_not_kept(bus: ComposeIOBus) -> None:
    exact, pattern, heard = [], [], []
    ns = bus.declare_command("verbs/x/request", scope=Scope.LOCAL, keeps_value=False)
    bus.subscribe("verbs/x/request", lambda name, new, old: exact.append((new, old)))
    bus.subscribe_pattern("verbs/*", lambda name, new, old: pattern.append(new))
    bus.on_message(lambda msg: heard.append(msg.value))
    for body in ({"request_id": "r-1"}, {"request_id": "r-1"}, {"request_id": "r-2"}):
        bus.publish_state("verbs/x/request", body)
    assert [new for new, _ in exact] == [{"request_id": "r-1"}, {"request_id": "r-1"},
                                         {"request_id": "r-2"}]
    assert all(old is None for _, old in exact)          # a value is never left for the next
    assert pattern == heard == [new for new, _ in exact]
    assert bus.get_state("verbs/x/request") is None and ns.raw_value is None
    assert (ns.command, ns.keeps_value) == (True, False)
    assert ns.to_dict()["keeps_value"] is False


def test_a_command_that_keeps_no_value():
    check_handed_on_not_kept(ComposeIOBus(bus_id="b"))


def check_a_later_subscriber_is_given_none(bus: ComposeIOBus) -> None:
    """Two values are published, then an exact and a pattern subscriber come. Neither is given
    anything when it subscribes; on ANY name that alone holds, since subscribe hands nothing at
    the join. What fails on a name that keeps its value is the next publish, of the last value
    again: a later subscriber must be called, with None as old, so it is given none of the
    earlier values, neither as old nor by an equal value going unreported."""
    for body in ({"request_id": "r-1"}, {"request_id": "r-2"}):
        bus.publish_state("verbs/x/request", body)
    exact, pattern = [], []
    bus.subscribe("verbs/x/request", lambda name, new, old: exact.append((new, old)))
    bus.subscribe_pattern("verbs/*", lambda name, new, old: pattern.append((new, old)))
    assert exact == pattern == [], "given something when it subscribed"
    bus.publish_state("verbs/x/request", {"request_id": "r-2"})
    assert exact == [({"request_id": "r-2"}, None)], f"later exact subscriber was given {exact}"
    assert pattern == [({"request_id": "r-2"}, None)], f"later pattern subscriber was given {pattern}"


def test_a_subscriber_that_comes_later_is_given_none_of_them():
    bus = ComposeIOBus(bus_id="b")
    bus.declare_command("verbs/x/request", scope=Scope.LOCAL, keeps_value=False)
    check_a_later_subscriber_is_given_none(bus)
    assert bus.get_state("verbs/x/request") is None


def test_negative_control_a_later_subscriber_of_a_name_that_keeps_its_value_is_red():
    """The same check on a command that keeps its value (keeps_value not given) must go red, at
    the later exact subscriber: it is called not at all for the last value again."""
    bus = ComposeIOBus(bus_id="b")
    bus.declare_command("verbs/x/request", scope=Scope.LOCAL)
    with pytest.raises(AssertionError, match="later exact subscriber was given"):
        check_a_later_subscriber_is_given_none(bus)
    assert bus.get_state("verbs/x/request") == {"request_id": "r-2"}


def test_a_value_that_arrives_through_a_connector_reaches_every_subscriber():
    """Two buses on one LocalTransport: b declares the name, a publishes on it. The value that
    arrives at b is handed to b's exact, pattern and on_message subscribers alike, and b's
    namespace then holds no value (get_state reads None)."""
    wire = LocalTransport()
    a = ComposeIOBus(bus_id="a", local_transport=wire)
    b = ComposeIOBus(bus_id="b", local_transport=wire)
    a.start()
    b.start()
    try:
        b.declare_command("verbs/x/request", keeps_value=False)
        exact, pattern, heard = [], [], []
        b.subscribe("verbs/x/request", lambda name, new, old: exact.append((new, old)))
        b.subscribe_pattern("verbs/*", lambda name, new, old: pattern.append((new, old)))
        b.on_message(lambda msg: heard.append(msg.value)
                     if msg.namespace == "verbs/x/request" else None)
        a.publish_state("verbs/x/request", {"r": 1})
        assert exact == [({"r": 1}, None)], f"exact subscriber of b was given {exact}"
        assert pattern == [({"r": 1}, None)], f"pattern subscriber of b was given {pattern}"
        assert heard == [{"r": 1}], f"on_message of b was given {heard}"
        assert b.get_state("verbs/x/request") is None
    finally:
        a.stop()
        b.stop()


# The critical path through a connector. stamp_and_send_critical lands the value on the sender's
# own namespace and hands its pattern subscribers the value, then sends the frame; a retry sends
# the same write again by the same function.
NAME = "verbs/x/request"
FIXED_LINE = "bus._notify_pattern_subs(resolved_ns, new, old)"
OLD_LINE = "bus._notify_pattern_subs(resolved_ns, ns.value, old)"


def with_the_old_line(source: str) -> str:
    """A copy of critical.py's source (or of the function) with the line as it was before the
    fix: the pattern subscribers given `ns.value`, read after a name that keeps no value is reset."""
    assert source.count(FIXED_LINE) == 1, "the line to plant is not in the source as expected"
    return source.replace(FIXED_LINE, OLD_LINE)


def check_a_critical_write_reaches_the_senders_pattern_subscriber() -> None:
    """Two buses on one LocalTransport; a declares the name keeps_value=False and sends a critical
    write to an acker that never answers, then pumps once past its one retry. The sender's pattern
    subscriber is given the value at the send and at the retry, and a's namespace holds no value."""
    wire = LocalTransport()
    a = ComposeIOBus(bus_id="a", local_transport=wire)
    b = ComposeIOBus(bus_id="b", local_transport=wire)
    a.start()
    b.start()
    origin = None
    try:
        a.declare_command(NAME, keeps_value=False)
        b.declare_command(NAME, keeps_value=False)
        pattern, crossed = [], []
        a.subscribe_pattern("verbs/*", lambda name, new, old: pattern.append((new, old)))
        b.on_message(lambda msg: crossed.append(msg.value) if msg.namespace == NAME
                     and (msg.data or {}).get("_priority") == "critical" else None)
        # One retry offset (50 ms) and a fault that never comes, driven by pump: the retries that
        # are due depend on the `now` passed, never on how fast the runner is.
        origin = critical.CriticalAckOrigin(a, backoff_ms=(50,), fault_grace_ms=10**9,
                                            auto_retry=False)
        origin.publish_critical(NAME, {"r": 1}, ack_from=["nobody"], source="o")
        assert crossed == [{"r": 1}], f"the critical write did not cross the connector: {crossed}"
        assert pattern == [({"r": 1}, None)], f"pattern subscriber of the sender was given {pattern}"
        assert a.get_state(NAME) is None
        origin.pump(now=time.monotonic() + 0.06)
        assert crossed == [{"r": 1}] * 2, f"the retry did not cross the connector: {crossed}"
        assert pattern == [({"r": 1}, None)] * 2, \
            f"pattern subscriber of the sender was given {pattern} after the retry"
        assert a.get_state(NAME) is None
    finally:
        if origin is not None:
            origin.close()
        a.stop()
        b.stop()


def test_a_critical_write_through_a_connector_reaches_the_senders_pattern_subscriber():
    check_a_critical_write_reaches_the_senders_pattern_subscriber()


def test_negative_control_the_old_critical_line_is_red(monkeypatch):
    """A planted fault: stamp_and_send_critical as it was, built from a copy of its own source
    with the old line. The same check must go red at the sender's pattern subscriber."""
    scope = dict(vars(critical))
    exec(compile(with_the_old_line(inspect.getsource(critical.stamp_and_send_critical)),
                 critical.__file__, "exec"), scope)
    monkeypatch.setattr(critical, "stamp_and_send_critical", scope["stamp_and_send_critical"])
    with pytest.raises(AssertionError,
                       match=r"pattern subscriber of the sender was given \[\(None, None\)\]"):
        check_a_critical_write_reaches_the_senders_pattern_subscriber()


# The class, by structure: every call of _notify_pattern_subs in the package hands the pattern
# subscribers the value the publish returned, never one read back from the namespace, which on a
# name that keeps no value has been reset by then.
VALUE_READS = {"value", "raw_value", "current"}


def pattern_notifies_that_read_the_value_back(source: str, filename: str) -> tuple[int, list[str]]:
    """-> (the calls of _notify_pattern_subs in `source`, the findings). A finding is a call whose
    new value (the second argument, or new_value=) reads the namespace's value: an attribute
    `value`, `raw_value` or `current` (state_engine.current), getattr of one of them, or get_state;
    or a call whose new value cannot be read (*args, **kwargs, none given)."""
    calls, findings = 0, []
    for node in ast.walk(ast.parse(source, filename)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = (func.attr if isinstance(func, ast.Attribute)
                else func.id if isinstance(func, ast.Name) else None)
        if name != "_notify_pattern_subs":
            continue
        calls += 1
        where = f"{filename}:{node.lineno}"
        if any(isinstance(arg, ast.Starred) for arg in node.args) or \
                any(kw.arg is None for kw in node.keywords):
            findings.append(f"{where}: the new value cannot be read (*args or **kwargs)")
            continue
        new = node.args[1] if len(node.args) > 1 else next(
            (kw.value for kw in node.keywords if kw.arg == "new_value"), None)
        if new is None:
            findings.append(f"{where}: no new value is passed")
            continue
        for sub in ast.walk(new):
            reads = (isinstance(sub, ast.Attribute) and sub.attr in VALUE_READS) or (
                isinstance(sub, ast.Call) and (
                    (isinstance(sub.func, ast.Name) and sub.func.id == "getattr"
                     and len(sub.args) > 1 and isinstance(sub.args[1], ast.Constant)
                     and sub.args[1].value in VALUE_READS)
                    or (isinstance(sub.func, ast.Attribute) and sub.func.attr == "get_state")))
            if reads:
                findings.append(f"{where}: passes {ast.unparse(new)} as the new value")
                break
    return calls, findings


def test_no_pattern_notify_in_composebus_reads_the_value_back():
    package = Path(composebus.__file__).parent
    calls, findings, files = 0, [], set()
    for path in sorted(package.rglob("*.py")):
        rel = path.relative_to(package).as_posix()
        n, found = pattern_notifies_that_read_the_value_back(path.read_text(encoding="utf-8"), rel)
        calls += n
        findings += found
        if n:
            files.add(rel)
    # The scan must have seen the calls it exists for, or a pass means nothing.
    assert {"bus.py", "peer/critical.py"} <= files and calls >= 4, \
        f"the scan of {package} saw {calls} calls, in {sorted(files)}"
    assert not findings, "\n".join(findings)


def test_negative_control_the_guard_is_red_on_the_old_line():
    """The guard on a copy of critical.py: green as it is, red with the old line, and red with each
    other way of reading the value back."""
    source = inspect.getsource(critical)
    assert pattern_notifies_that_read_the_value_back(source, "peer/critical.py") == (1, [])
    calls, findings = pattern_notifies_that_read_the_value_back(with_the_old_line(source),
                                                                "peer/critical.py")
    assert calls == 1 and len(findings) == 1 and "passes ns.value as" in findings[0], findings
    for form in ("ns.raw_value", "ns.state_engine.current", 'getattr(ns, "value")',
                 "bus.get_state(resolved_ns)", "new_value=ns.value"):
        line = (f"bus._notify_pattern_subs(resolved_ns, old_value=old, {form})" if "=" in form
                else f"bus._notify_pattern_subs(resolved_ns, {form}, old)")
        planted = source.replace(FIXED_LINE, line)
        assert pattern_notifies_that_read_the_value_back(planted, "peer/critical.py")[1], form


def test_an_exact_subscriber_that_raises_leaves_no_value():
    """The raise reaches the publisher, as for any namespace, and the rest of that publish is not
    run (the pattern and on_message subscribers hear nothing); the namespace still holds no
    value, and the next publish gives the exact subscriber the default as its old value."""
    bus = ComposeIOBus(bus_id="b")
    ns = bus.declare_command("verbs/x/request", scope=Scope.LOCAL, keeps_value=False)
    olds, pattern, heard, raising = [], [], [], [True]

    def exact(name, new, old):
        olds.append(old)
        if raising[0]:
            raise RuntimeError("a subscriber's bug")
    bus.subscribe("verbs/x/request", exact)
    bus.subscribe_pattern("verbs/*", lambda name, new, old: pattern.append(new))
    bus.on_message(lambda msg: heard.append(msg.value))
    with pytest.raises(RuntimeError, match="a subscriber's bug"):
        bus.publish_state("verbs/x/request", {"request_id": "r-1"})
    assert olds == [None] and pattern == heard == []
    assert bus.get_state("verbs/x/request") is None and ns.raw_value is None
    raising[0] = False
    bus.publish_state("verbs/x/request", {"request_id": "r-2"})
    assert olds == [None, None]
    assert pattern == heard == [{"request_id": "r-2"}]
    assert bus.get_state("verbs/x/request") is None


def test_keeps_value_only_false_can_be_declared():
    bus = ComposeIOBus(bus_id="b")
    with pytest.raises(ValueError):
        bus.declare_command("c", keeps_value=True)
    ns = bus.declare_command("c")
    assert ns.keeps_value is True and "keeps_value" not in ns.to_dict()
    bus.publish_state("c", {"a": 1})
    assert bus.get_state("c") == {"a": 1}                # every other namespace is as before


def test_negative_control_a_kept_value_is_red(monkeypatch):
    """A planted fault: the namespace keeps its value. The check must go red."""
    monkeypatch.setattr(Namespace, "keeps_value", True, raising=False)
    real = ComposeIOBus.declare_command

    def keeps(self, name, scope=Scope.AUTO, expiry_s=None, *, keeps_value=None):
        ns = real(self, name, scope, expiry_s)
        return ns
    monkeypatch.setattr(ComposeIOBus, "declare_command", keeps)
    with pytest.raises(AssertionError):
        check_handed_on_not_kept(ComposeIOBus(bus_id="b"))
