"""What each way of subscribing receives, and the refusal of a pattern in an exact call
([SPEC:CXC-PATSUB] [CXC-PS-DELIVERY], [CXC-PS-NO-SILENT-SUBSCRIBE]).

Two kinds of test live here, and the names say which:

* ``test_exact_call_refuses_*``: the FAULT. ``subscribe("a/*")`` and ``subscribe_events("a/*")`` used to
  accept the name, make a namespace literally called ``a/*``, and never deliver anything. They must raise.
* ``test_contract_*``: the delivery contract, pinned as it stands. The asymmetry between an exact subscriber
  (on change) and a pattern subscriber (on every receipt) is on purpose and relied on, so these pass before and
  after the fix; they fail the day someone makes the two agree.
"""
import pytest

from composebus.bus import ComposeIOBus

PATTERN_NAMES = ["a/*", "*", "a/*/b", "*/ga", "a*"]


@pytest.fixture
def b():
    bus = ComposeIOBus(bus_id="t")
    bus.start(announce_time=False)
    yield bus
    bus.stop()


# ---- the fault: a pattern handed to an exact call ------------------------------------------------

@pytest.mark.parametrize("name", PATTERN_NAMES)
def test_exact_call_refuses_state_pattern(b, name):
    with pytest.raises(ValueError, match="subscribe_pattern"):
        b.subscribe(name, lambda *a: None)
    assert name not in b.namespaces, "a refused subscribe must not leave a dead namespace behind"


@pytest.mark.parametrize("name", PATTERN_NAMES)
def test_exact_call_refuses_event_pattern(b, name):
    with pytest.raises(ValueError, match="subscribe_pattern"):
        b.subscribe_events(name, lambda *a: None)
    assert name not in b.namespaces


MQTT_WILDCARD_NAMES = ["a/#", "a/+", "#", "+", "a/+/b"]


@pytest.mark.parametrize("name", MQTT_WILDCARD_NAMES)
def test_exact_state_call_refuses_mqtt_wildcard(b, name):
    with pytest.raises(ValueError, match=r"subscribe\(.*subscribe_pattern|MQTT"):
        b.subscribe(name, lambda *a: None)
    assert name not in b.namespaces


@pytest.mark.parametrize("name", MQTT_WILDCARD_NAMES)
def test_exact_event_call_refuses_mqtt_wildcard(b, name):
    with pytest.raises(ValueError, match=r"subscribe_events\("):
        b.subscribe_events(name, lambda *a: None)
    assert name not in b.namespaces


def test_exact_call_still_takes_every_ordinary_name(b):
    hits = []
    b.subscribe("a/b", lambda ns, new, old: hits.append(("s", ns, new)))
    b.subscribe_events("a/e", lambda ns, et, d: hits.append(("e", ns, et)))
    b.publish_state("a/b", 1)
    b.publish_event("a/e", "fired")
    assert hits == [("s", "a/b", 1), ("e", "a/e", "fired")]


def test_module_subscribe_refuses_too(b):
    from composebus.module import Module
    m = Module(module_id="m", role="test")
    b.register_module(m)
    with pytest.raises(ValueError, match="subscribe_pattern"):
        m.subscribe("a/*", lambda *a: None)


# ---- the delivery contract, as it stands (passes before and after) -------------------------------

def test_contract_exact_is_on_change_pattern_is_on_every_receipt(b):
    c = {"exact": 0, "pattern": 0}
    b.subscribe("n/x", lambda *a: c.__setitem__("exact", c["exact"] + 1))
    b.subscribe_pattern("n/*", lambda *a: c.__setitem__("pattern", c["pattern"] + 1))
    for _ in range(5):
        b.publish_state("n/x", {"i": 1})
    assert c == {"exact": 1, "pattern": 5}


def test_contract_pattern_gets_states_only_never_events_or_logs(b):
    got, logs = [], []
    b.register_namespace("x/l", "json", mode="log")
    b.subscribe_pattern("x/*", lambda *a: got.append(a))
    b.subscribe_events("x/l", lambda ns, et, d: logs.append(et))    # the exact event call DOES see a log entry
    b.publish_event("x/e", "fired", {"k": 1})
    b.publish_log("x/l", "a line")
    assert logs == ["log_entry"]
    assert got == []
    b.publish_state("x/s", 7)
    assert [g[:2] for g in got] == [("x/s", 7)]


def test_contract_exact_events_reach_exact_event_subscriber_only(b):
    ev, st = [], []
    b.subscribe_events("x/e", lambda ns, et, d: ev.append(et))
    b.subscribe("x/e", lambda *a: st.append(a))
    b.publish_event("x/e", "fired")
    assert ev == ["fired"] and st == []


def test_contract_exact_name_given_to_subscribe_pattern_is_an_exact_subscription(b):
    # one mechanism: a name with no glob keeps ON-CHANGE semantics even through the pattern call
    n = []
    b.subscribe_pattern("p/x", lambda *a: n.append(a))
    for _ in range(3):
        b.publish_state("p/x", 1)
    assert len(n) == 1


def test_contract_trailing_glob_matches_the_prefix_itself_and_late_members(b):
    seen = []
    b.subscribe_pattern("a/*", lambda ns, new, old: seen.append(ns))
    b.publish_state("a", 1)
    b.publish_state("a/late/member", 2)
    b.publish_state("ab", 3)          # not under "a/"
    assert seen == ["a", "a/late/member"]
