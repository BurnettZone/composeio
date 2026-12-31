"""Host-runnable (broker-free) tests for the `relay_actuator:` block —
the break-before-make relay-bank OUTPUT actuator ([CXC-HAL-ACTUATE]).

Mirrors the on-device lowering asserted in
firmware/reactive_core/src/host_test_main.cpp; keeps the Python parser and the
C++ RelayActuatorSpec in step.
"""

import os
import re

import pytest

from composeio.render.engine.parser import parse_compose_yaml
from composeio.render.engine.relay_actuator import (
    NONE_PIN,
    RelayActuatorError,
    parse_gpio,
    parse_relay_actuator,
)

REPO = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..")
)
OFFICE = os.path.join(REPO, "compose_projects", "office_devices")


# --- parse_gpio -------------------------------------------------------------

def test_parse_gpio_forms():
    assert parse_gpio("mcu.GPIO33") == 33
    assert parse_gpio("GPIO25") == 25
    assert parse_gpio("26") == 26
    assert parse_gpio("none") == NONE_PIN
    assert parse_gpio(None) == NONE_PIN
    assert parse_gpio("-1") == NONE_PIN


def test_parse_gpio_rejects_rails():
    with pytest.raises(RelayActuatorError):
        parse_gpio("mcu.3V3")
    with pytest.raises(RelayActuatorError):
        parse_gpio("GND")


# --- parse_relay_actuator ---------------------------------------------------

FAN_BLOCK = {
    "subscribes": "office_fan/speed",
    "active_high": True,
    "dead_time_ms": 80,
    "default": "off",
    "pins": ["mcu.GPIO32", "mcu.GPIO33", "mcu.GPIO25", "mcu.GPIO26"],
    "states": [
        {"value": "off", "pin": "none"},
        {"value": "low", "pin": "mcu.GPIO33"},
        {"value": "medium", "pin": "mcu.GPIO25"},
        {"value": "high", "pin": "mcu.GPIO26"},
    ],
}


def test_relay_actuator_lowers():
    ra = parse_relay_actuator(FAN_BLOCK)
    assert ra.subscribes == "office_fan/speed"
    assert ra.active_high is True
    assert ra.dead_time_ms == 80
    assert ra.default == "off"
    assert ra.pins == (32, 33, 25, 26)
    assert ra.values == ("off", "low", "medium", "high")
    assert ra.pin_for("off") == NONE_PIN
    assert ra.pin_for("low") == 33
    assert ra.pin_for("medium") == 25
    assert ra.pin_for("high") == 26
    assert ra.pin_for("turbo") is None  # unknown -> None (withheld on device)


def test_state_pin_must_be_owned():
    bad = dict(FAN_BLOCK)
    bad["pins"] = ["GPIO33"]
    bad["states"] = [
        {"value": "low", "pin": "GPIO33"},
        {"value": "high", "pin": "GPIO26"},  # not owned
    ]
    with pytest.raises(RelayActuatorError, match="not one of the owned pins"):
        parse_relay_actuator(bad)


def test_requires_subscribes_and_states():
    with pytest.raises(RelayActuatorError):
        parse_relay_actuator({"pins": ["GPIO33"], "states": [{"value": "low", "pin": "GPIO33"}]})
    with pytest.raises(RelayActuatorError):
        parse_relay_actuator({"subscribes": "x/speed", "pins": ["GPIO33"]})


def test_default_must_be_declared_state():
    bad = dict(FAN_BLOCK)
    bad["default"] = "turbo"
    with pytest.raises(RelayActuatorError, match="default"):
        parse_relay_actuator(bad)


def test_duplicate_state_value_rejected():
    bad = dict(FAN_BLOCK)
    bad["states"] = FAN_BLOCK["states"] + [{"value": "low", "pin": "mcu.GPIO32"}]
    with pytest.raises(RelayActuatorError, match="duplicate"):
        parse_relay_actuator(bad)


# --- the fail-safe keys ------------------------------------------------------

def test_failsafe_defaults_when_not_named():
    ra = parse_relay_actuator(FAN_BLOCK)
    assert ra.link_loss_off_s == 300
    assert ra.stored_speed_at_start == "open"
    assert ra.retained_settle_ms == 3000
    assert ra.stored_speed_at_return == "open"


STORED_KEYS = ("stored_speed_at_start", "stored_speed_at_return")


@pytest.mark.parametrize("key", STORED_KEYS)
def test_stored_speed_keys_open_apply_and_missing(key):
    other = STORED_KEYS[1 - STORED_KEYS.index(key)]
    for word in ("open", "apply"):
        ra = parse_relay_actuator(dict(FAN_BLOCK, **{key: word}))
        assert getattr(ra, key) == word
        assert getattr(ra, other) == "open"          # the other key is not touched
    assert getattr(parse_relay_actuator(FAN_BLOCK), key) == "open"   # missing = open


@pytest.mark.parametrize("key", STORED_KEYS)
@pytest.mark.parametrize("bad", ["closed", "Open", "APPLY", "Apply", "true", "false", "yes",
                                 "no", "1", "0", "on", "applied", "open apply", "open ", " open", "apply\n", "", True, False,
                                 1, 0, None, ["open"], {"a": 1}, 1.5])
def test_stored_speed_keys_refuse_any_other_value(key, bad):
    with pytest.raises(RelayActuatorError, match=key):
        parse_relay_actuator(dict(FAN_BLOCK, **{key: bad}))


def test_old_key_names_are_not_read():
    """No alias: a file that still names an old key is read as if it were absent."""
    old = {"start_open_" + "until_new": False, "apply_stored_on_" + "return": True}
    ra = parse_relay_actuator(dict(FAN_BLOCK, **old))
    assert (ra.stored_speed_at_start, ra.stored_speed_at_return) == ("open", "open")


def test_failsafe_keys_are_read():
    block = dict(FAN_BLOCK, link_loss_off_s=60, stored_speed_at_start="apply",
                 retained_settle_ms=1500)
    ra = parse_relay_actuator(block)
    assert (ra.link_loss_off_s, ra.stored_speed_at_start, ra.retained_settle_ms) == (
        60, "apply", 1500)
    assert parse_relay_actuator(dict(FAN_BLOCK, link_loss_off_s=0)).link_loss_off_s == 0


@pytest.mark.parametrize("key,value", [
    ("link_loss_off_s", -1), ("link_loss_off_s", 86401), ("link_loss_off_s", "300"),
    ("link_loss_off_s", True), ("retained_settle_ms", -5),
    ("retained_settle_ms", 60001),
])
def test_failsafe_keys_are_checked(key, value):
    with pytest.raises(RelayActuatorError, match=key):
        parse_relay_actuator(dict(FAN_BLOCK, **{key: value}))


# --- the three numbers: a whole decimal number in range, or the config is refused ---------------------------

NUMBER_KEYS = {"link_loss_off_s": 86400, "retained_settle_ms": 60000, "dead_time_ms": 60000}

# The same list as relay_failsafe_tests.cpp (test_config_numbers_are_strict): the same verdict for these inputs,
# not for every possible input (a quoted key, a quoted value on the next line of a flow map, a quoted value outside
# the relay block or in a comment after an apostrophe differ; see controller_config.cpp, relay_numbers_quoted).
REFUSED_NUMBERS = [
    "0.4", "-0.4", "nan", ".nan", "5m", "1_000", "off", "on", "true", "false", "null", "~",
    '"300"', "'300'", '""', "300.0", "3e2", "0x10", "0b1", "+5", "010", "00", "-0", "-1",
    ".5", "5.", "inf", "3 00", "99999999999", "4294967296", "2147483648"]
REFUSED_SHAPES = ["", " [300]", " {a: 1}", " []"]


def _fan_text_with(key, value=None):
    """The real office_fan file with ``key`` set to ``value`` (raw YAML text), or removed when ``value`` is None."""
    path = os.path.join(OFFICE, "office_fan", "office_fan.compose.yaml")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    pattern = re.compile(r"^  " + key + r":.*\n", re.M)
    assert len(pattern.findall(text)) == 1, key
    line = "" if value is None else f"  {key}:{value if value[:1] == ' ' else ' ' + value}\n"
    return pattern.sub(lambda m: line, text)


def _parse_text(tmp_path, text):
    path = tmp_path / "x.compose.yaml"
    path.write_text(text, encoding="utf-8")
    return parse_compose_yaml(str(path))


@pytest.mark.parametrize("key", NUMBER_KEYS)
@pytest.mark.parametrize("value", REFUSED_NUMBERS + REFUSED_SHAPES)
def test_a_number_that_is_not_a_whole_decimal_number_in_range_is_refused(tmp_path, key, value):
    with pytest.raises(RelayActuatorError, match=key):
        _parse_text(tmp_path, _fan_text_with(key, value))


@pytest.mark.parametrize("key,high", NUMBER_KEYS.items())
def test_plain_numbers_in_range_are_read_and_a_missing_key_is_the_default(tmp_path, key, high):
    default = {"link_loss_off_s": 300, "retained_settle_ms": 3000, "dead_time_ms": 80}[key]
    for text, want in ((str(high), high), ("0", 0), ("120", 120), ("7   # a comment", 7)):
        assert getattr(_parse_text(tmp_path, _fan_text_with(key, text)).relay_actuator, key) == want
    assert getattr(_parse_text(tmp_path, _fan_text_with(key, None)).relay_actuator, key) == default
    with pytest.raises(RelayActuatorError, match=key):
        _parse_text(tmp_path, _fan_text_with(key, str(high + 1)))


@pytest.mark.parametrize("value", [-1, -80, True, False, 60001, 0.5, "80", None, [80]])
def test_dead_time_ms_refuses_a_negative_a_bool_and_anything_not_a_whole_number(value):
    with pytest.raises(RelayActuatorError, match="dead_time_ms"):
        parse_relay_actuator(dict(FAN_BLOCK, dead_time_ms=value))


def test_dead_time_ms_limits_and_default():
    assert parse_relay_actuator(dict(FAN_BLOCK, dead_time_ms=0)).dead_time_ms == 0
    assert parse_relay_actuator(dict(FAN_BLOCK, dead_time_ms=60000)).dead_time_ms == 60000
    block = dict(FAN_BLOCK)
    del block["dead_time_ms"]
    assert parse_relay_actuator(block).dead_time_ms == 80


def test_active_high_default_and_value():
    block = dict(FAN_BLOCK)
    del block["active_high"]
    assert parse_relay_actuator(block).active_high is True
    assert parse_relay_actuator(dict(FAN_BLOCK, active_high=False)).active_high is False


@pytest.mark.parametrize("key,high", NUMBER_KEYS.items())
def test_the_limits_to_the_unit(key, high):
    assert getattr(parse_relay_actuator(dict(FAN_BLOCK, **{key: high})), key) == high
    assert getattr(parse_relay_actuator(dict(FAN_BLOCK, **{key: 0})), key) == 0
    for bad in (high + 1, -1):
        with pytest.raises(RelayActuatorError, match=key):
            parse_relay_actuator(dict(FAN_BLOCK, **{key: bad}))


# --- the real fetched configs parse end-to-end ------------------------------

@pytest.mark.parametrize("device", ["office_fan", "office_hepa"])
def test_real_compose_yaml_parses(device):
    path = os.path.join(OFFICE, device, f"{device}.compose.yaml")
    comp = parse_compose_yaml(path)
    ra = comp.relay_actuator
    assert ra is not None, "relay_actuator hung on the Composition"
    assert ra.subscribes == f"{device}/speed"
    assert ra.pins == (32, 33, 25, 26)
    assert ra.pin_for("off") == NONE_PIN
    assert ra.pin_for("low") == 33
    assert ra.pin_for("medium") == 25
    assert ra.pin_for("high") == 26
    assert ra.dead_time_ms == 80
    assert ra.active_high is True
    assert ra.default == "off"


@pytest.mark.parametrize("device", ["office_fan", "office_hepa"])
def test_real_compose_yaml_names_the_failsafe(device):
    path = os.path.join(OFFICE, device, f"{device}.compose.yaml")
    ra = parse_compose_yaml(path).relay_actuator
    word = "open" if device == "office_fan" else "apply"
    assert (ra.link_loss_off_s, ra.stored_speed_at_start, ra.retained_settle_ms,
            ra.stored_speed_at_return) == (300, word, 3000, word)
