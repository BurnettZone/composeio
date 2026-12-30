/*
 * relay_actuator.cpp — [SPEC:CXC-EMBED-REACTIVE] [CXC-ER-HAL] /
 * [SPEC:CXC-HAL] [CXC-HAL-ACTUATE].  See relay_actuator.h for the model and
 * the break-before-make + dead-time invariant.
 */

#include "relay_actuator.h"

#include <cstring>

void RelayActuator::_drive(int pin, bool energized) {
    if (pin < 0 || !_sink) return;
    /* polarity: an active-HIGH relay energizes on a HIGH level. */
    const bool level = _spec->active_high ? energized : !energized;
    _sink(_sink_user, pin, level);
}

bool RelayActuator::_resolve(const char* value, int& pin) const {
    if (!_spec || !value) return false;
    for (const auto& st : _spec->states) {
        if (st.value == value) { pin = st.pin; return true; }
    }
    return false;
}

const char* RelayActuator::_open_name() const {
    if (!_spec) return "";
    for (const auto& st : _spec->states)
        if (st.pin < 0) return st.value.c_str();
    return "";
}

int RelayActuator::_open_all() {
    int fired = 0;
    for (int p : _spec->pins) { _drive(p, /*energized=*/false); fired++; }
    _current = _open_name();
    _target_pin = -1;
    _armed = false;
    return fired;
}

void RelayActuator::configure(const RelayActuatorSpec* spec, uint32_t now_ms) {
    _spec = spec;
    _connects = 0;
    _last_link = now_ms;
    _settle_from = 0;
    _filter = false;
    _settling = false;
    _expired = false;
    _current.clear();
    _target_pin = -1;
    _armed = false;
    _due_ms = 0;
    _error.clear();
    if (!_spec) return;
    /* SAFE BOOT BASELINE + defined initial state: every owned relay pin
     * de-energized -> the fan is OFF the instant the pins are live.  Break-
     * before-make's precondition (all open) holds from the very first
     * on_value. */
    for (int p : _spec->pins) _drive(p, /*energized=*/false);
}

void RelayActuator::begin(uint32_t now_ms) {
    if (!_spec) return;
    if (_spec->stored_speed_at_start == StoredSpeed::Open) {
        /* every relay is already open (configure); the default is NOT closed:
         * only a new speed does that. */
        _current = _open_name();
        _target_pin = -1;
        _armed = false;
        return;
    }
    on_value(_spec->default_value.c_str(), now_ms);
}

bool RelayActuator::settling(uint32_t now_ms) const {
    if (!_spec || !_settling || _spec->retained_settle_ms <= 0) return false;
    return (uint32_t)(now_ms - _settle_from) <
           (uint32_t)_spec->retained_settle_ms;
}

void RelayActuator::link_up(uint32_t now_ms) {
    if (!_spec) return;
    _connects++;
    _last_link = now_ms;
    /* which connects hand over a stored copy that must not close a relay:
     * the first after a start (stored_speed_at_start: open), and every later
     * one (stored_speed_at_return: open, and link_loss_off_s > 0), so that
     * coming back never closes a relay. */
    _filter = (_connects == 1)
                  ? _spec->stored_speed_at_start == StoredSpeed::Open
                  : _spec->link_loss_off_s > 0;
    /* stored_speed_at_return: apply: at every later connect the stored speed
     * is applied (through break-before-make), after a short loss as after the
     * link-loss off.  Neither the flag nor the second lock keeps it out. */
    if (_connects > 1 && _spec->stored_speed_at_return == StoredSpeed::Apply)
        _filter = false;
    _settling = _filter;
    _settle_from = now_ms;
}

void RelayActuator::link_seen(uint32_t now_ms) {
    if (!_spec) return;
    /* a stall restarts a window that was still open at the previous pass, so
     * that a stored speed waiting in the socket is not read as new when the
     * loop was stuck; a window that had already run out stays shut. */
    const bool window_was_open =
        _settling && (uint32_t)(_last_link - _settle_from) <
                         (uint32_t)_spec->retained_settle_ms;
    if (window_was_open && (uint32_t)(now_ms - _last_link) > kStallMs)
        _settle_from = now_ms;
    _last_link = now_ms;
    _expired = false;
}

bool RelayActuator::link_check(uint32_t now_ms) {
    if (!_spec || _spec->link_loss_off_s <= 0 || _expired) return false;
    const uint32_t limit_ms = (uint32_t)_spec->link_loss_off_s * 1000u;
    if ((uint32_t)(now_ms - _last_link) < limit_ms) return false;
    _expired = true;
    _open_all();
    return true;
}

int RelayActuator::on_value(const char* value, uint32_t now_ms) {
    return on_arrival(value, now_ms, ArrivalOrigin::Live);
}

int RelayActuator::on_arrival(const char* value, uint32_t now_ms,
                              ArrivalOrigin origin) {
    if (!_spec) return 0;
    _error.clear();

    int pin = -1;
    if (!_resolve(value, pin)) {
        _error = _spec->ns + ": unknown relay state '" +
                 std::string(value ? value : "") + "' withheld";
        return 0;                            /* leave relays as-is */
    }

    /* A speed the client marked Stored or Unknown, or one that comes inside the
     * settle window (the second lock), is the broker's stored copy.  It never
     * closes a relay: the same as the running one changes nothing, a different
     * one opens everything (the speed was set while the link was away, and
     * which one is wanted is for a new speed to say). */
    const bool marked = _filter && origin != ArrivalOrigin::Live;
    if (marked || settling(now_ms)) {
        if (_current == (value ? value : "")) return 0;
        _error = _spec->ns + ": stored speed '" + std::string(value ? value : "") +
                 "' differs from the running one; relays opened, waiting for a new speed";
        if (_target_pin < 0 && !_armed) return 0;   /* already open */
        return _open_all();
    }
    _expired = false;

    /* on-change: an unchanged state with no pending make is a no-op. */
    if (!_armed && _current == (value ? value : ""))
        return 0;

    /* BREAK: de-energize EVERY owned relay pin, unconditionally, before any
     * make.  This is the motor-safety core — no two speed relays ever
     * overlap.  A re-command mid-sequence simply re-breaks and re-arms. */
    int fired = 0;
    for (int p : _spec->pins) { _drive(p, /*energized=*/false); fired++; }

    _current = value ? value : "";
    _target_pin = pin;

    if (pin < 0) {
        /* off / pin-less state: all open, nothing to make. */
        _armed = false;
        return fired;
    }

    /* MAKE is deferred by the dead-time — armed for tick(). */
    _armed = true;
    _due_ms = now_ms + (uint32_t)(_spec->dead_time_ms > 0 ? _spec->dead_time_ms
                                                          : 0);
    return fired;
}

int RelayActuator::tick(uint32_t now_ms) {
    if (!_armed) return 0;
    /* signed wrap-safe compare (millis() wraps at ~49 days) */
    if ((int32_t)(now_ms - _due_ms) < 0) return 0;
    _armed = false;
    if (_target_pin < 0) return 0;           /* defensive: off has no make */
    _drive(_target_pin, /*energized=*/true);
    return 1;
}
