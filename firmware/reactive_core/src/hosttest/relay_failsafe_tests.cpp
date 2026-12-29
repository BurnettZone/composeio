/*
 * relay_failsafe_tests.cpp — host tests for the relay bank's fail-safe rules
 * ([CXC-HAL-RELAY-ACTUATOR]): every owned relay opens after the link has been
 * lost for link_loss_off_s seconds, and neither a return nor a start closes
 * one; only a NEW speed does.  Own counters, folded into host_test_main.
 *
 * Time is simulated: every call gets a millis() value the test chooses, so the
 * 4 min 59 s / 5 min 1 s edges, the settle window and the 49-day rollover are
 * exact.  The sink records every pin level with the simulated time and checks
 * the motor rule on every drive in every test: a pin is closed only when every
 * other owned pin is open and has been open for at least dead_time_ms.
 *
 * What these tests do not prove: that the board's loop, its task or its client
 * library call these functions as modelled (that is controller_main.cpp, which
 * only builds on the device) and what the relay board does with its pins when
 * the chip resets.
 */

#include "../relay_actuator.h"
#include "../controller_config.h"

#include <cstdint>
#include <cstdio>
#include <cstring>
#include <map>
#include <string>
#include <vector>

static int fs_checks = 0;
static int fs_fail = 0;

#define FCHECK(cond, msg) do {                                              \
    fs_checks++;                                                            \
    if (!(cond)) { fs_fail++; printf("FAIL [relay-failsafe] %s (line %d)\n", msg, __LINE__); } \
} while (0)

namespace {

const uint32_t SEC = 1000u;

/* The simulated clock the sink reads, and the motor-rule recorder. */
struct Bank {
    uint32_t now = 0;
    std::map<int, bool> closed;          /* pin -> closed now               */
    std::map<int, uint32_t> opened_at;   /* pin -> time it last opened       */
    int dead_ms = 80;
    int violations = 0;                  /* motor-rule breaches              */
    int closes = 0;                      /* make events                      */
    uint32_t last_close_at = 0;
    int last_close_pin = -1;
};

Bank g;

void sink(void*, int pin, bool level) {
    if (level) {                         /* active-high: HIGH = closed       */
        for (const auto& kv : g.closed)
            if (kv.first != pin && kv.second) g.violations++;      /* two closed */
        for (const auto& kv : g.opened_at)
            if (kv.first != pin && (uint32_t)(g.now - kv.second) < (uint32_t)g.dead_ms)
                g.violations++;                                  /* dead-time  */
        g.closes++;
        g.last_close_at = g.now;
        g.last_close_pin = pin;
    } else if (g.closed[pin] || !g.opened_at.count(pin)) {
        g.opened_at[pin] = g.now;
    }
    g.closed[pin] = level;
}

int closed_count() {
    int n = 0;
    for (const auto& kv : g.closed) if (kv.second) n++;
    return n;
}
bool pin_closed(int pin) { return g.closed.count(pin) && g.closed[pin]; }

RelayActuatorSpec fan_spec() {
    RelayActuatorSpec s;
    s.present = true;
    s.ns = "office_fan/speed";
    s.pins = {32, 33, 25, 26};
    s.active_high = true;
    s.dead_time_ms = 80;
    s.default_value = "off";
    s.states = {{"off", -1}, {"low", 33}, {"medium", 25}, {"high", 26}};
    return s;
}

/* A rig = spec + actuator + the clock.  start() is what setup() does. */
struct Rig {
    RelayActuatorSpec spec;
    RelayActuator ra;
    uint32_t pass_t = 0;                 /* time of the last loop() pass     */
    Rig() : spec(fan_spec()) {}
    void start(uint32_t t) {
        g = Bank();
        g.now = t;
        ra.set_sink(sink, nullptr);
        ra.configure(&spec, t);
        ra.begin(t);
        pass_t = t;
    }
    void at(uint32_t t) { g.now = t; }
    /* the shell's connect path, then the first pass of loop() */
    void connect(uint32_t t) { at(t); ra.link_up(t); ra.link_seen(t); pass_t = t; }
    /* loop() passes every 250 ms while the link is up, up to and including t */
    void up_until(uint32_t t) {
        while ((uint32_t)(t - pass_t) > 250) {
            pass_t += 250; at(pass_t); ra.link_seen(pass_t); ra.tick(pass_t);
        }
        pass_t = t; at(t); ra.link_seen(t);
    }
    /* a speed arrives (callback); a make that is due is fired by the next tick */
    void speed(const char* v, uint32_t t) { at(t); ra.on_value(v, t); }
    void run(uint32_t t) { at(t); ra.tick(t); }
    /* a new speed, then enough time for the dead-time */
    void set(const char* v, uint32_t t) {
        up_until(t); speed(v, t); run(t + 100); pass_t = t + 100; ra.link_seen(pass_t);
    }
};

}  // namespace

/* --- the tests ---------------------------------------------------------- */

static void test_start_open() {
    Rig r; r.start(1000);
    FCHECK(closed_count() == 0, "start: every relay open");
    FCHECK(strcmp(r.ra.current(), "off") == 0, "start: current is the open state");

    /* R-B: the stored speed delivered at the first connect is not new. */
    r.connect(20 * SEC);
    r.speed("low", 20 * SEC + 40);
    r.run(20 * SEC + 400);
    FCHECK(closed_count() == 0, "R-B: a retained speed at the first connect closes nothing");
    FCHECK(!r.ra.sequencing(), "R-B: and arms no make");

    /* a speed set after the window is new */
    r.up_until(20 * SEC + 3000);
    r.speed("low", 20 * SEC + 3000);
    r.run(20 * SEC + 3100);
    FCHECK(pin_closed(33) && closed_count() == 1, "R-B: a new speed after the window closes its relay");
    FCHECK(g.violations == 0, "R-B: motor rule held");
}

static void test_start_default_not_closed() {
    Rig r; r.spec.default_value = "low"; r.start(500);
    r.run(5000);
    FCHECK(closed_count() == 0, "start: a default other than off is not closed (start_open_until_new)");
    r.spec.start_open_until_new = false;
    r.start(500);
    r.run(5000);
    FCHECK(pin_closed(33), "old behaviour (rule off): the default is closed");
}

static void test_old_behaviour_when_rules_off() {
    Rig r; r.spec.start_open_until_new = false; r.spec.link_loss_off_s = 0; r.start(0);
    r.connect(10 * SEC);
    r.speed("medium", 10 * SEC + 20);
    r.run(10 * SEC + 200);
    FCHECK(pin_closed(25), "rules off: a speed at connect closes (as before)");
    r.ra.link_seen(11 * SEC);
    FCHECK(!r.ra.link_check(11 * SEC + 3600 * SEC), "link_loss_off_s 0: never opens");
    FCHECK(pin_closed(25), "link_loss_off_s 0: relay still closed");
}

static void test_link_loss_edges() {
    for (int variant = 0; variant < 2; variant++) {
        const bool before = (variant == 0);       /* 4 min 59 s, else 5 min 1 s */
        Rig r; r.start(0);
        r.connect(10 * SEC);
        r.set("medium", 60 * SEC);
        FCHECK(pin_closed(25), "running at medium");
        const uint32_t seen = 100 * SEC;
        r.at(seen); r.ra.link_seen(seen);            /* last time the link was up */
        FCHECK(!r.ra.link_check(seen + 299 * SEC), "4 min 59 s: not opened");
        FCHECK(pin_closed(25), "4 min 59 s: still closed");
        const uint32_t back = seen + (before ? 299 * SEC : 301 * SEC);
        bool opened = false;
        if (!before) { r.at(seen + 300 * SEC); opened = r.ra.link_check(seen + 300 * SEC); }
        if (!before) {
            FCHECK(opened, "5 min: opened");
            FCHECK(closed_count() == 0, "5 min: every relay open");
            FCHECK(strcmp(r.ra.current(), "off") == 0, "5 min: state reads off");
            FCHECK(!r.ra.link_check(seen + 301 * SEC), "opened once, not again");
        }
        /* the link returns */
        r.connect(back);
        /* the broker hands over the stored speed */
        r.speed("medium", back + 30);
        r.run(back + 300);
        if (before) FCHECK(pin_closed(25) && closed_count() == 1, "back after 4 min 59 s: fan keeps its speed");
        else        FCHECK(closed_count() == 0, "back after 5 min 1 s: stored speed does not close");
        /* a new speed after the window */
        r.up_until(back + 5 * SEC);
        r.speed("high", back + 5 * SEC);
        r.run(back + 5 * SEC + 100);
        FCHECK(pin_closed(26) && closed_count() == 1, "a new speed after the return closes");
        FCHECK(g.violations == 0, "motor rule held (link-loss path)");
    }
}

static void test_same_speed_again() {
    Rig r; r.start(0);
    r.connect(1 * SEC);
    r.set("medium", 10 * SEC);
    const int closes = g.closes;
    r.up_until(20 * SEC);
    r.speed("medium", 20 * SEC);                     /* same value, live */
    r.run(20 * SEC + 200);
    FCHECK(g.closes == closes && pin_closed(25), "same speed while running: no thrash");

    /* after an expiry the same speed set again is a new speed */
    r.ra.link_seen(30 * SEC);
    FCHECK(r.ra.link_check(30 * SEC + 300 * SEC), "expired");
    r.connect(400 * SEC);
    r.up_until(400 * SEC + 10 * SEC);
    r.speed("medium", 400 * SEC + 10 * SEC);
    r.run(400 * SEC + 10 * SEC + 200);
    FCHECK(pin_closed(25) && closed_count() == 1, "same speed set again after the expiry closes");
    FCHECK(g.violations == 0, "motor rule held (same speed)");
}

static void test_retained_at_reconnect() {
    Rig r; r.start(0);
    r.connect(1 * SEC);
    r.set("medium", 10 * SEC);
    /* link lost 1 minute, comes back: stored copy equals the running speed */
    r.ra.link_seen(100 * SEC);
    r.connect(160 * SEC);
    r.speed("medium", 160 * SEC + 20);
    r.run(160 * SEC + 300);
    FCHECK(pin_closed(25) && closed_count() == 1, "reconnect, stored = running: nothing changes");
    /* link lost again, stored copy now differs (set while the board was away) */
    r.up_until(200 * SEC);
    r.connect(230 * SEC);
    r.speed("high", 230 * SEC + 20);
    r.run(230 * SEC + 300);
    FCHECK(closed_count() == 0, "reconnect, stored differs: relays open, high not closed");
    FCHECK(!r.ra.sequencing(), "no make armed for a stored speed");
    r.set("high", 230 * SEC + 6 * SEC);
    FCHECK(pin_closed(26), "and a new high then closes");
    /* a stored copy that arrives with nothing retained: no message, no change */
    r.up_until(300 * SEC);
    r.connect(310 * SEC);
    r.run(320 * SEC);
    FCHECK(pin_closed(26), "reconnect with nothing stored: fan keeps its speed");
    FCHECK(g.violations == 0, "motor rule held (reconnect)");
}

static void test_settle_boundary_and_stall() {
    Rig r; r.start(0);
    r.connect(10 * SEC);
    r.speed("low", 10 * SEC + 2999);
    r.run(10 * SEC + 3200);
    FCHECK(closed_count() == 0, "2999 ms after the connect: stored copy");
    r.speed("low", 10 * SEC + 3000);
    r.run(10 * SEC + 3200);
    FCHECK(pin_closed(33), "3000 ms after the connect: a new speed");

    /* a stall inside the window (loop stuck 8 s): the window restarts */
    Rig s; s.start(0);
    s.at(10 * SEC); s.ra.link_up(10 * SEC);
    s.at(18 * SEC); s.ra.link_seen(18 * SEC);          /* first pass, 8 s late */
    s.speed("low", 18 * SEC + 100);
    s.run(18 * SEC + 400);
    FCHECK(closed_count() == 0, "stall before the first pass: stored copy is still not new");
    s.speed("low", 18 * SEC + 3000);
    s.run(18 * SEC + 3200);
    FCHECK(pin_closed(33), "after the restarted window a speed is new");

    /* settle 0 turns the filter off */
    Rig z; z.spec.retained_settle_ms = 0; z.start(0);
    z.connect(10 * SEC);
    z.speed("low", 10 * SEC + 1);
    z.run(10 * SEC + 200);
    FCHECK(pin_closed(33), "retained_settle_ms 0: no filter");
}

static void test_stall_after_window() {
    /* the window is over; the loop then stalls (a 5 s fetch); a speed that
     * comes right after the stall is a new speed, not a stored one */
    Rig r; r.start(0);
    r.connect(10 * SEC);
    r.up_until(20 * SEC);
    r.at(25 * SEC); r.ra.link_seen(25 * SEC);
    r.speed("low", 25 * SEC + 50);
    r.run(25 * SEC + 300);
    FCHECK(pin_closed(33), "a stall after the window does not turn a new speed into a stored one");
}

static void test_never_connected() {
    /* rule R-B off and a default that closes: a board that never reaches the
     * broker is opened 5 min after its start, counted from the start */
    Rig r; r.spec.start_open_until_new = false; r.spec.default_value = "low";
    r.start(1000 * SEC);
    r.run(1000 * SEC + 200);
    FCHECK(pin_closed(33), "default low is closed (rule R-B off)");
    FCHECK(!r.ra.link_check(1000 * SEC + 299 * SEC), "never connected: 4 min 59 s after the start, not opened");
    FCHECK(r.ra.link_check(1000 * SEC + 301 * SEC), "never connected: 5 min 1 s after the start, opened");
    FCHECK(closed_count() == 0, "never connected: open");
}

static void test_cut_moment() {
    const uint32_t seen = 100 * SEC, cut = seen + 300 * SEC;
    /* A: the check runs, then the link returns, then a speed in the same ms */
    {
        Rig r; r.start(0); r.connect(1 * SEC); r.set("medium", 10 * SEC);
        r.at(seen); r.ra.link_seen(seen);
        r.at(cut); r.ra.link_check(cut);
        r.ra.link_up(cut); r.ra.link_seen(cut);
        r.speed("high", cut);
        r.run(cut + 200);
        FCHECK(closed_count() == 0, "cut A: a speed in the moment of the return is not new, relays open");
        FCHECK(g.violations == 0, "cut A: motor rule held");
    }
    /* B: the link returns first, then the check, then a speed */
    {
        Rig r; r.start(0); r.connect(1 * SEC); r.set("medium", 10 * SEC);
        r.at(seen); r.ra.link_seen(seen);
        r.at(cut); r.ra.link_up(cut); r.ra.link_seen(cut);
        r.ra.link_check(cut);
        r.speed("high", cut);
        r.run(cut + 200);
        FCHECK(!pin_closed(26), "cut B: high is not closed by a speed in the return window");
        FCHECK(closed_count() <= 1, "cut B: never two closed");
        FCHECK(g.violations == 0, "cut B: motor rule held");
    }
    /* C: a new speed at the last moment the link was seen, then the cut */
    {
        Rig r; r.start(0); r.connect(1 * SEC); r.set("medium", 10 * SEC);
        r.at(seen); r.ra.link_seen(seen);
        r.speed("high", seen); r.run(seen + 100);
        FCHECK(pin_closed(26), "cut C: the speed just before the cut is applied");
        r.at(cut - 1);
        FCHECK(!r.ra.link_check(cut - 1), "cut C: 1 ms before 5 min: not opened");
        r.at(cut);
        FCHECK(r.ra.link_check(cut), "cut C: at 5 min: opened");
        FCHECK(closed_count() == 0, "cut C: open after the cut");
        FCHECK(g.violations == 0, "cut C: motor rule held");
    }
    /* D: a make still waiting for its dead-time when the cut fires */
    {
        Rig r; r.start(0); r.connect(1 * SEC);
        r.at(seen); r.ra.link_seen(seen);
        r.speed("low", cut - 20);                 /* make armed for cut + 60 */
        r.at(cut); r.ra.link_check(cut);
        FCHECK(!r.ra.sequencing(), "cut D: the open cancels the armed make");
        r.run(cut + 200);
        FCHECK(closed_count() == 0, "cut D: the make never fires");
    }
}

static void test_rollover() {
    /* the link is last seen 100 s before millis() wraps; the cut is after it */
    const uint32_t seen = 0xFFFFFFFFu - 100 * SEC;
    Rig r; r.start(seen - 60 * SEC);
    r.connect(seen - 50 * SEC);
    r.set("medium", seen - 40 * SEC);
    FCHECK(pin_closed(25), "rollover: running at medium");
    r.at(seen); r.ra.link_seen(seen);
    FCHECK(!r.ra.link_check(seen + 50 * SEC), "rollover: 50 s, before the wrap: not opened");
    FCHECK(!r.ra.link_check(seen + 299 * SEC), "rollover: 4 min 59 s across the wrap: not opened");
    FCHECK(pin_closed(25), "rollover: still closed");
    FCHECK(r.ra.link_check(seen + 301 * SEC), "rollover: 5 min 1 s across the wrap: opened");
    FCHECK(closed_count() == 0, "rollover: open");

    /* the settle window and the make's dead-time across the wrap */
    Rig w; w.start(0xFFFFFF00u - 5000);
    w.connect(0xFFFFFF00u);
    w.speed("low", 0xFFFFFF00u + 0x300);          /* 768 ms later, past the wrap */
    w.run(0xFFFFFF00u + 0x400);
    FCHECK(closed_count() == 0, "rollover: stored speed across the wrap is not new");
    w.speed("low", 0xFFFFFF00u + 5000);
    w.run(0xFFFFFF00u + 5200);
    FCHECK(pin_closed(33), "rollover: a new speed across the wrap closes");
    FCHECK(g.violations == 0, "rollover: motor rule held");
}

static void test_break_before_make_paths() {
    Rig r; r.start(0);
    r.connect(1 * SEC);
    r.set("low", 10 * SEC);
    r.set("high", 11 * SEC);
    r.set("medium", 12 * SEC);
    /* a speed during the dead-time of another */
    r.up_until(13 * SEC);
    r.speed("low", 13 * SEC); r.speed("high", 13 * SEC + 10); r.run(13 * SEC + 200);
    FCHECK(pin_closed(26) && closed_count() == 1, "re-command inside the dead-time: only the last makes");
    /* expiry, return, a new speed right after the window */
    r.ra.link_seen(20 * SEC);
    r.ra.link_check(20 * SEC + 300 * SEC);
    r.connect(330 * SEC);
    r.speed("low", 330 * SEC + 3000); r.run(330 * SEC + 3200);
    FCHECK(pin_closed(33) && closed_count() == 1, "after return: new speed makes one relay");
    FCHECK(g.violations == 0, "motor rule held on every path above");
    /* a bad value is withheld, and in the window as well */
    r.ra.link_seen(400 * SEC);
    r.connect(420 * SEC);
    const int before = g.closes;
    r.speed("turbo", 420 * SEC + 10);
    FCHECK(g.closes == before, "unknown speed in the window: withheld");
}

static void test_config_lowering() {
    const char* base =
        "app:\n  id: x\n"
        "namespaces:\n  - name: x/speed\n    state_engine: enum\n    values: [\"off\", low]\n"
        "relay_actuator:\n  subscribes: x/speed\n  pins: [mcu.GPIO33]\n"
        "  states:\n    - {value: \"off\", pin: none}\n    - {value: low, pin: mcu.GPIO33}\n";
    std::string text = base;
    ControllerConfig c = controller_config_parse(text.c_str(), text.size());
    FCHECK(c.ok() && c.relay.present, "a block that names no fail-safe key lowers");
    FCHECK(c.relay.link_loss_off_s == 300, "default link_loss_off_s is 300");
    FCHECK(c.relay.start_open_until_new, "default start_open_until_new is on");
    FCHECK(c.relay.retained_settle_ms == 3000, "default retained_settle_ms is 3000");

    text = std::string(base) + "  link_loss_off_s: 60\n  start_open_until_new: false\n  retained_settle_ms: 1500\n";
    c = controller_config_parse(text.c_str(), text.size());
    FCHECK(c.ok() && c.relay.link_loss_off_s == 60 && !c.relay.start_open_until_new &&
           c.relay.retained_settle_ms == 1500, "named keys are read");

    text = std::string(base) + "  link_loss_off_s: 0\n";
    c = controller_config_parse(text.c_str(), text.size());
    FCHECK(c.ok() && c.relay.link_loss_off_s == 0, "0 is accepted (rule off)");

    text = std::string(base) + "  link_loss_off_s: -1\n";
    c = controller_config_parse(text.c_str(), text.size());
    FCHECK(!c.ok(), "a negative link_loss_off_s is refused");
    text = std::string(base) + "  link_loss_off_s: 90000\n";
    c = controller_config_parse(text.c_str(), text.size());
    FCHECK(!c.ok(), "a link_loss_off_s above a day is refused");
    text = std::string(base) + "  retained_settle_ms: 70000\n";
    c = controller_config_parse(text.c_str(), text.size());
    FCHECK(!c.ok(), "a retained_settle_ms above a minute is refused");
}

static void test_check_once() {
    Rig r; r.start(0);
    r.connect(1 * SEC);
    r.set("low", 5 * SEC);
    r.ra.link_seen(10 * SEC);
    FCHECK(r.ra.link_check(10 * SEC + 300 * SEC), "expiry reports once");
    FCHECK(!r.ra.link_check(10 * SEC + 301 * SEC), "and not again until the link is seen");
    FCHECK(r.ra.link_expired(), "flag set");
    r.ra.link_seen(400 * SEC);
    FCHECK(!r.ra.link_expired(), "seen: flag cleared");
}

int relay_failsafe_tests(int* out_checks) {
    fs_checks = 0;
    fs_fail = 0;
    test_start_open();
    test_start_default_not_closed();
    test_old_behaviour_when_rules_off();
    test_link_loss_edges();
    test_same_speed_again();
    test_retained_at_reconnect();
    test_settle_boundary_and_stall();
    test_stall_after_window();
    test_never_connected();
    test_cut_moment();
    test_rollover();
    test_break_before_make_paths();
    test_config_lowering();
    test_check_once();
    if (out_checks) *out_checks = fs_checks;
    return fs_fail;
}
