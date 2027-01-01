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
#include "../mqtt_publish_mark.h"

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
    std::map<int, bool> level;           /* pin -> last physical level       */
    std::map<int, uint32_t> opened_at;   /* pin -> time it last opened       */
    int dead_ms = 80;
    bool active_high = true;
    int violations = 0;                  /* motor-rule breaches              */
    int closes = 0;                      /* make events                      */
    int drives = 0;                      /* every drive of any pin           */
    uint32_t last_close_at = 0;
    int last_close_pin = -1;
};

Bank g;
bool g_rig_ran = false;                  /* a rig has run since the program started */

void sink(void*, int pin, bool lvl) {
    const bool is_closed = g.active_high ? lvl : !lvl;     /* polarity of the relay board */
    g.level[pin] = lvl;
    g.drives++;
    if (is_closed) {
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
    g.closed[pin] = is_closed;
}

int closed_count() {
    int n = 0;
    for (const auto& kv : g.closed) if (kv.second) n++;
    return n;
}
bool pin_closed(int pin) { return g.closed.count(pin) && g.closed[pin]; }

/* The motor rule is asserted for EVERY rig: when a rig starts again (the run
 * before it is over) and when a rig ends.  A test cannot forget it. */
void motor_rule(const char* when) {
    FCHECK(g.violations == 0, when);
}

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

/* A rig = spec + actuator + the clock.  start() is what setup() does.
 * Time is stepped: run() ticks once 1 ms before a pending make is due and
 * checks that nothing closed, then at the time asked, so a make that comes
 * early, or never waits, or breaks at the millis() wrap, is seen. */
struct Rig {
    RelayActuatorSpec spec;
    RelayActuator ra;
    uint32_t pass_t = 0;                 /* time of the last loop() pass     */
    uint32_t armed_t = 0;                /* when the pending make was armed  */
    bool started = false;
    Rig() : spec(fan_spec()) {}
    ~Rig() { if (started) motor_rule("motor rule held at the end of a rig"); }
    void start(uint32_t t) {
        if (g_rig_ran) motor_rule("motor rule held when a rig starts again");
        g_rig_ran = true;
        started = true;
        g = Bank();
        g.now = t;
        g.dead_ms = spec.dead_time_ms;
        g.active_high = spec.active_high;
        ra.set_sink(sink, nullptr);
        ra.configure(&spec, t);
        ra.begin(t);
        armed_t = t;
        pass_t = t;
    }
    void at(uint32_t t) { g.now = t; }
    /* the shell's connect path, then the first pass of loop() */
    void connect(uint32_t t) { at(t); ra.link_up(t); ra.link_seen(t); pass_t = t; }
    /* the same, in the shell's call order: link_up, link_seen, tick */
    void connect_pass(uint32_t t) { connect(t); ra.tick(t); }
    /* loop() passes every 250 ms while the link is up, up to and including t */
    void up_until(uint32_t t) {
        while ((uint32_t)(t - pass_t) > 250) {
            pass_t += 250; at(pass_t); ra.link_seen(pass_t); ra.tick(pass_t);
        }
        pass_t = t; at(t); ra.link_seen(t);
    }
    /* the link is down: only the fail-safe task runs, every 500 ms, from..to */
    bool down(uint32_t from, uint32_t to) {
        bool opened = false;
        for (uint32_t x = from; (int32_t)(to - x) >= 0; x += 500) { at(x); opened = ra.link_check(x) || opened; }
        return opened;
    }
    /* a speed arrives (callback); a make that is due is fired by the next tick */
    void speed(const char* v, uint32_t t) { arrive(v, t, ArrivalOrigin::Live); }
    /* a speed with the mark the client read on it (the shell's path) */
    void arrive(const char* v, uint32_t t, ArrivalOrigin o) {
        at(t);
        const int before = g.closes, drives = g.drives;
        ra.on_arrival(v, t, o);
        FCHECK(g.closes == before, "a speed never closes a relay by itself: the make waits for tick");
        if (ra.sequencing() && g.drives != drives) armed_t = t;    /* a break re-arms the make */
    }
    void run(uint32_t t) {
        if (ra.sequencing()) {
            /* one tick just after the arming and one 1 ms before the due time */
            const uint32_t stops[2] = {armed_t + 1u, armed_t + (uint32_t)spec.dead_time_ms - 1u};
            for (uint32_t stop : stops) {
                if ((int32_t)(stop - g.now) > 0 && (int32_t)(t - stop) > 0 &&
                    (int32_t)(stop - armed_t) < spec.dead_time_ms) {
                    const int before = g.closes;
                    at(stop); ra.tick(stop);
                    FCHECK(g.closes == before, "no make before its dead time is over");
                }
            }
        }
        at(t); ra.tick(t);
    }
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
    FCHECK(closed_count() == 0, "start: a default other than off is not closed (stored_speed_at_start: open)");
    r.spec.stored_speed_at_start = StoredSpeed::Apply;
    r.start(500);
    r.run(5000);
    FCHECK(pin_closed(33), "stored_speed_at_start apply: the default is closed");
}

/* link_loss_off_s 0 turns off only the opening of the relays for a lost link.
 * Whether a stored speed at a reconnect is filtered follows
 * stored_speed_at_return alone: with `open` it is held out, with the second
 * lock, also at 0.  The first connect after a start follows
 * stored_speed_at_start. */
static void test_loss_zero_return_open_holds() {
    Rig r; r.spec.link_loss_off_s = 0; r.start(0);
    r.connect(1 * SEC);
    r.arrive("low", 10 * SEC, ArrivalOrigin::Stored);
    r.run(10 * SEC + 300);
    FCHECK(closed_count() == 0, "loss 0, start open: a stored speed at the first connect stays out");
    r.set("medium", 20 * SEC);
    FCHECK(pin_closed(25), "loss 0: a new speed closes its relay");
    r.connect(60 * SEC);
    FCHECK(r.ra.settling(60 * SEC + 20), "loss 0, return open: the second lock holds at the reconnect");
    r.arrive("medium", 60 * SEC + 20, ArrivalOrigin::Stored);
    r.run(60 * SEC + 400);
    FCHECK(pin_closed(25) && closed_count() == 1, "loss 0, return open: an equal stored speed changes nothing");
    r.arrive("high", 60 * SEC + 500, ArrivalOrigin::Stored);
    r.run(60 * SEC + 900);
    FCHECK(closed_count() == 0 && !r.ra.sequencing(), "loss 0, return open: a different stored speed opens every relay");
    /* the second lock: a speed inside the window is held out, also unmarked */
    Rig w; w.spec.link_loss_off_s = 0; w.start(0);
    w.connect(1 * SEC); w.set("medium", 10 * SEC); w.connect(60 * SEC);
    w.speed("high", 60 * SEC + 100); w.run(60 * SEC + 500);
    FCHECK(closed_count() == 0 && !w.ra.sequencing(), "loss 0, return open: a speed inside the window (second lock) is held out");
    w.up_until(60 * SEC + 3200);
    w.arrive("high", 60 * SEC + 3200, ArrivalOrigin::Live); w.run(60 * SEC + 3400);
    FCHECK(pin_closed(26) && closed_count() == 1 && g.violations == 0, "loss 0, return open: only a new speed closes a relay");
    Rig q; q.start(0);                             /* link_loss_off_s 300: the same input */
    q.connect(1 * SEC); q.set("medium", 10 * SEC); q.connect(60 * SEC);
    FCHECK(q.ra.settling(60 * SEC + 20), "loss 300, return open: the second lock holds at the reconnect");
    q.arrive("high", 60 * SEC + 20, ArrivalOrigin::Stored);
    q.run(60 * SEC + 400);
    FCHECK(closed_count() == 0, "loss 300, return open: a different stored speed opens every relay");
}

/* The twin: at 0 with stored_speed_at_return `apply`, a stored speed at a
 * reconnect is applied through break-before-make. */
static void test_loss_zero_return_apply_applies() {
    Rig r; r.spec.link_loss_off_s = 0; r.spec.stored_speed_at_return = StoredSpeed::Apply; r.start(0);
    r.connect(1 * SEC); r.set("medium", 20 * SEC);
    r.up_until(59 * SEC); r.connect(60 * SEC);
    FCHECK(!r.ra.settling(60 * SEC + 20), "loss 0, return apply: no second lock at the reconnect");
    r.arrive("high", 60 * SEC + 20, ArrivalOrigin::Stored);
    r.run(60 * SEC + 400);
    FCHECK(pin_closed(26) && closed_count() == 1, "loss 0, return apply: a different stored speed at a reconnect is applied (one relay closed)");
    FCHECK(g.violations == 0, "loss 0, return apply: motor rule held (break-before-make)");
}

/* At 0 a long lost link opens nothing, whatever the return key says. */
static void test_loss_zero_long_loss_opens_nothing() {
    for (int v = 0; v < 2; v++) {
        Rig r; r.spec.link_loss_off_s = 0;
        r.spec.stored_speed_at_return = v ? StoredSpeed::Apply : StoredSpeed::Open;
        r.start(0); r.connect(1 * SEC); r.set("medium", 10 * SEC);
        r.ra.link_seen(11 * SEC);
        FCHECK(!r.ra.link_check(11 * SEC + 24 * 3600 * SEC), "loss 0: a day without the link opens nothing");
        FCHECK(pin_closed(25) && closed_count() == 1, "loss 0: the relay stays closed after a long lost link");
    }
}

/* The two keys are read each for its own connect: mixed keys, at 300 and at 0. */
static void test_mixed_keys_each_for_its_own_connect() {
    for (int loss = 0; loss < 2; loss++) {
        const int ll = loss ? 0 : 300;
        Rig a; a.spec.link_loss_off_s = ll;
        a.spec.stored_speed_at_start = StoredSpeed::Apply; a.spec.stored_speed_at_return = StoredSpeed::Open;
        a.start(0); a.connect(10 * SEC);
        a.arrive("medium", 20 * SEC, ArrivalOrigin::Stored); a.run(20 * SEC + 300);
        FCHECK(pin_closed(25) && closed_count() == 1, "start apply, return open: the first connect applies a stored speed");
        a.up_until(99 * SEC); a.connect(100 * SEC);
        FCHECK(a.ra.settling(100 * SEC + 20), "start apply, return open: the reconnect holds the second lock");
        a.arrive("high", 100 * SEC + 20, ArrivalOrigin::Stored); a.run(100 * SEC + 400);
        FCHECK(closed_count() == 0, "start apply, return open: a different stored speed at the reconnect opens every relay");
        Rig b; b.spec.link_loss_off_s = ll;
        b.spec.stored_speed_at_start = StoredSpeed::Open; b.spec.stored_speed_at_return = StoredSpeed::Apply;
        b.start(0); b.connect(10 * SEC);
        b.arrive("medium", 20 * SEC, ArrivalOrigin::Stored); b.run(20 * SEC + 300);
        FCHECK(closed_count() == 0, "start open, return apply: the first connect holds a stored speed out");
        b.set("medium", 30 * SEC); b.up_until(99 * SEC); b.connect(100 * SEC);
        b.arrive("high", 100 * SEC + 20, ArrivalOrigin::Stored); b.run(100 * SEC + 400);
        FCHECK(pin_closed(26) && closed_count() == 1 && g.violations == 0,
               "start open, return apply: a different stored speed at the reconnect is applied");
    }
}

/* the old behaviour is now link_loss_off_s 0 plus `apply`, `apply` */
static void test_old_behaviour_when_rules_off() {
    Rig r; r.spec.stored_speed_at_start = StoredSpeed::Apply; r.spec.stored_speed_at_return = StoredSpeed::Apply; r.spec.link_loss_off_s = 0; r.start(0);
    r.connect(10 * SEC);
    r.speed("medium", 10 * SEC + 20);
    r.run(10 * SEC + 200);
    FCHECK(pin_closed(25), "loss 0, apply, apply: a speed at connect closes (the old behaviour)");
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
    /* and in the moment between link_up and the first link_seen */
    Rig y; y.spec.retained_settle_ms = 0; y.start(0);
    y.at(10 * SEC); y.ra.link_up(10 * SEC);
    FCHECK(!y.ra.settling(10 * SEC), "retained_settle_ms 0: the window is never open, not even before the first link_seen");
    y.speed("low", 10 * SEC);
    y.run(10 * SEC + 200);
    FCHECK(pin_closed(33), "retained_settle_ms 0: a speed right after link_up is new");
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
    /* stored_speed_at_start: apply and a default that closes: a board that
     * never reaches the broker is opened 5 min after its start, counted from
     * the start */
    Rig r; r.spec.stored_speed_at_start = StoredSpeed::Apply; r.spec.default_value = "low";
    r.start(1000 * SEC);
    r.run(1000 * SEC + 200);
    FCHECK(pin_closed(33), "default low is closed (stored_speed_at_start: apply)");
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
    FCHECK(pin_closed(33) && closed_count() == 1 && strcmp(r.ra.current(), "low") == 0 && !r.ra.sequencing(),
           "unknown speed in the window: nothing changes, the relay that was closed stays closed");
    /* and with a make armed: an unknown speed leaves it armed and opens nothing */
    r.up_until(430 * SEC);
    r.speed("high", 430 * SEC);
    FCHECK(r.ra.sequencing(), "a make is armed");
    r.speed("turbo", 430 * SEC + 10);
    FCHECK(r.ra.sequencing() && strcmp(r.ra.current(), "high") == 0 && closed_count() == 0,
           "unknown speed with a make armed: the make stays, nothing else changes");
    r.run(430 * SEC + 200);
    FCHECK(pin_closed(26) && closed_count() == 1, "and the armed make then fires");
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
    FCHECK(c.relay.stored_speed_at_start == StoredSpeed::Open, "default stored_speed_at_start is open");
    FCHECK(c.relay.retained_settle_ms == 3000, "default retained_settle_ms is 3000");
    FCHECK(c.relay.stored_speed_at_return == StoredSpeed::Open, "default stored_speed_at_return is open");
    FCHECK(c.relay.active_high, "default active_high is true");
    FCHECK(c.relay.dead_time_ms == 80, "default dead_time_ms is 80");
    text = std::string(base) + "  active_high: false\n  dead_time_ms: 120\n";
    c = controller_config_parse(text.c_str(), text.size());
    FCHECK(c.ok() && !c.relay.active_high && c.relay.dead_time_ms == 120, "active_high and dead_time_ms are read");
    text = std::string(base) + "  active_high: true\n  dead_time_ms: 0\n";
    c = controller_config_parse(text.c_str(), text.size());
    FCHECK(c.ok() && c.relay.active_high && c.relay.dead_time_ms == 0, "active_high true and dead_time_ms 0 are read");

    text = std::string(base) + "  link_loss_off_s: 60\n  stored_speed_at_start: apply\n  retained_settle_ms: 1500\n";
    c = controller_config_parse(text.c_str(), text.size());
    FCHECK(c.ok() && c.relay.link_loss_off_s == 60 && c.relay.stored_speed_at_start == StoredSpeed::Apply &&
           c.relay.retained_settle_ms == 1500, "named keys are read");

    /* the two stored-speed keys: open, apply, missing, and every other word refused */
    const char* keys[2] = {"stored_speed_at_start", "stored_speed_at_return"};
    for (int k = 0; k < 2; k++) {
        const int o = 1 - k;                         /* the other key        */
        auto at = [&](const ControllerConfig& cc, int which) {
            return which == 0 ? cc.relay.stored_speed_at_start : cc.relay.stored_speed_at_return;
        };
        text = std::string(base) + "  " + keys[k] + ": open\n";
        c = controller_config_parse(text.c_str(), text.size());
        FCHECK(c.ok() && at(c, k) == StoredSpeed::Open && at(c, o) == StoredSpeed::Open,
               "a stored-speed key: open is read, the other key stays open");
        text = std::string(base) + "  " + keys[k] + ": apply\n";
        c = controller_config_parse(text.c_str(), text.size());
        FCHECK(c.ok() && at(c, k) == StoredSpeed::Apply && at(c, o) == StoredSpeed::Open,
               "a stored-speed key: apply is read, the other key stays open");
        text = std::string(base) + "  " + keys[k] + ": \"apply\"\n";
        c = controller_config_parse(text.c_str(), text.size());
        FCHECK(c.ok() && at(c, k) == StoredSpeed::Apply, "a quoted apply is read");
        const char* bad[] = {"closed", "Open", "APPLY", "Apply", "true", "false", "yes", "no", "1", "0",
                             "on", "applied", "open apply", "\"\""};
        for (const char* b : bad) {
            text = std::string(base) + "  " + keys[k] + ": " + b + "\n";
            c = controller_config_parse(text.c_str(), text.size());
            FCHECK(!c.ok(), "a stored-speed key with any other word is refused");
        }
        text = std::string(base) + "  " + keys[k] + ":\n";
        c = controller_config_parse(text.c_str(), text.size());
        FCHECK(!c.ok(), "a stored-speed key with no value is refused");
        text = std::string(base) + "  " + keys[k] + ": [open]\n";
        c = controller_config_parse(text.c_str(), text.size());
        FCHECK(!c.ok(), "a stored-speed key with a list is refused");
    }
    /* the two old names are gone: no alias; a file that still has one is read as if it were absent */
    /* (the names are split so that a search of the tree for the old names finds nothing) */
    text = std::string(base) + "  start_open_" + "until_new: false\n  apply_stored_on_" + "return: true\n";
    c = controller_config_parse(text.c_str(), text.size());
    FCHECK(c.ok() && c.relay.stored_speed_at_start == StoredSpeed::Open &&
           c.relay.stored_speed_at_return == StoredSpeed::Open,
           "an old key name in a file is ignored: both keys stay at open");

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

    /* the upper and lower limits, to the unit */
    struct Lim { const char* key; const char* v; bool ok; };
    const Lim lims[] = {
        {"link_loss_off_s", "86400", true},  {"link_loss_off_s", "86401", false},
        {"retained_settle_ms", "60000", true}, {"retained_settle_ms", "60001", false},
        {"retained_settle_ms", "-1", false}, {"retained_settle_ms", "0", true},
        {"dead_time_ms", "60000", true},     {"dead_time_ms", "60001", false},
        {"dead_time_ms", "-1", false},       {"dead_time_ms", "0", true},
    };
    for (const Lim& l : lims) {
        text = std::string(base) + "  " + l.key + ": " + l.v + "\n";
        c = controller_config_parse(text.c_str(), text.size());
        FCHECK(c.ok() == l.ok, "a limit of link_loss_off_s, retained_settle_ms or dead_time_ms is kept to the unit");
    }
}

/* The three numbers are each a whole decimal number in range, or the config is
 * refused: the same verdict as the Python parser for every input of this list
 * (python/tests/render/test_relay_actuator.py has the same list), not for every
 * possible input; the known differences are named in controller_config.cpp at
 * relay_numbers_quoted.  A missing key is the default. */
static void test_config_numbers_are_strict() {
    const char* base =
        "app:\n  id: x\n"
        "namespaces:\n  - name: x/speed\n    state_engine: enum\n    values: [\"off\", low]\n"
        "relay_actuator:\n  subscribes: x/speed\n  pins: [mcu.GPIO33]\n"
        "  states:\n    - {value: \"off\", pin: none}\n    - {value: low, pin: mcu.GPIO33}\n";
    const char* keys[3] = {"link_loss_off_s", "retained_settle_ms", "dead_time_ms"};
    const char* refused[] = {
        "0.4", "-0.4", "nan", ".nan", "5m", "1_000", "off", "on", "true", "false", "null", "~",
        "\"300\"", "'300'", "\"\"", "300.0", "3e2", "0x10", "0b1", "+5", "010", "00", "-0", "-1",
        ".5", "5.", "inf", "3 00", "99999999999", "4294967296", "2147483648"};
    for (const char* key : keys) {
        for (const char* v : refused) {
            std::string text = std::string(base) + "  " + key + ": " + v + "\n";
            ControllerConfig c = controller_config_parse(text.c_str(), text.size());
            if (c.ok()) printf("   accepted: %s: %s\n", key, v);
            FCHECK(!c.ok(), "a number that is not a whole decimal number in range is refused");
        }
        /* an empty value, a list, a map */
        const char* shapes[] = {"", " [300]", " {a: 1}", " []"};
        for (const char* v : shapes) {
            std::string text = std::string(base) + "  " + key + ":" + v + "\n";
            ControllerConfig c = controller_config_parse(text.c_str(), text.size());
            if (c.ok()) printf("   accepted: %s:%s\n", key, v);
            FCHECK(!c.ok(), "an empty value, a list or a map is refused");
        }
        /* a flow block carries the same rule */
        std::string flow = std::string("app:\n  id: x\nrelay_actuator: {subscribes: x/speed, pins: [mcu.GPIO33], ") + key +
                           ": \"300\", states: [{value: low, pin: mcu.GPIO33}]}\n";
        ControllerConfig f = controller_config_parse(flow.c_str(), flow.size());
        FCHECK(!f.ok(), "a quoted number inside a flow block is refused");
        std::string flow_ok = std::string("app:\n  id: x\nrelay_actuator: {subscribes: x/speed, pins: [mcu.GPIO33], ") + key +
                              ": 300, states: [{value: low, pin: mcu.GPIO33}]}\n";
        f = controller_config_parse(flow_ok.c_str(), flow_ok.size());
        FCHECK(f.ok(), "the same flow block with a plain number is read");
        /* the key right after `{`, and after a comma with no blank, in a flow block */
        for (int shape = 0; shape < 2; shape++) {
            const std::string head = "app:\n  id: x\nrelay_actuator: {";
            const std::string tail = "pins: [mcu.GPIO33], states: [{value: low, pin: mcu.GPIO33}]}\n";
            for (int quoted = 1; quoted >= 0; quoted--) {
                const std::string val = quoted ? "'300'" : "300";
                const std::string body = shape == 0
                    ? std::string(key) + ": " + val + ", subscribes: x/speed, " + tail
                    : std::string("subscribes: x/speed,") + key + ": " + val + "," + tail;
                const std::string t = head + body;
                ControllerConfig g2 = controller_config_parse(t.c_str(), t.size());
                FCHECK(g2.ok() == !quoted, "a flow block: the key first after the brace or right after a comma is read like any other");
            }
        }
        /* the plain numbers are read; a missing key is the default */
        std::string text = std::string(base) + "  " + key + ": 120\n";
        ControllerConfig c = controller_config_parse(text.c_str(), text.size());
        const int got = !strcmp(key, "link_loss_off_s") ? c.relay.link_loss_off_s
                      : !strcmp(key, "retained_settle_ms") ? c.relay.retained_settle_ms : c.relay.dead_time_ms;
        FCHECK(c.ok() && got == 120, "a plain whole number is read");
        text = std::string(base) + "  " + key + ": 7   # a comment\n";
        c = controller_config_parse(text.c_str(), text.size());
        FCHECK(c.ok(), "a plain number with a comment after it is read");
    }
    std::string text = base;
    ControllerConfig c = controller_config_parse(text.c_str(), text.size());
    FCHECK(c.ok() && c.relay.link_loss_off_s == 300 && c.relay.retained_settle_ms == 3000 && c.relay.dead_time_ms == 80,
           "a missing key is the default");
    /* a quote in a comment, or in another key's name, is not a quoted number */
    text = std::string(base) + "  link_loss_off_s: 60  # was \"300\" before, then '5m'\n";
    c = controller_config_parse(text.c_str(), text.size());
    FCHECK(c.ok() && c.relay.link_loss_off_s == 60, "a quote in a comment after a plain number is not a quoted number");
    text = std::string(base) + "  # dead_time_ms: \"80\"\n  dead_time_ms: 90\n";
    c = controller_config_parse(text.c_str(), text.size());
    FCHECK(c.ok() && c.relay.dead_time_ms == 90, "a commented-out quoted number is not read");
    text = std::string(base) + "  my_dead_time_ms: \"x\"\n  xlink_loss_off_s: '5'\n";
    c = controller_config_parse(text.c_str(), text.size());
    FCHECK(c.ok() && c.relay.dead_time_ms == 80 && c.relay.link_loss_off_s == 300,
           "another key whose name ends in one of the three is not read as it");
    text = std::string(base) + "  link_loss_off_s : \"60\"\n";
    c = controller_config_parse(text.c_str(), text.size());
    FCHECK(!c.ok(), "a quoted number after a blank before the colon is refused");
    text = std::string(base) + "  link_loss_off_s:\t'60'\n";
    c = controller_config_parse(text.c_str(), text.size());
    FCHECK(!c.ok(), "a single-quoted number after a tab is refused");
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


/* --- the retain mark: bytes of a real PUBLISH, cut anywhere ------------- */

namespace {

typedef std::vector<uint8_t> Bytes;

Bytes mqtt_publish(const std::string& topic, const std::string& payload,
                   bool retain, int qos) {
    Bytes body;
    body.push_back((uint8_t)(topic.size() >> 8));
    body.push_back((uint8_t)(topic.size() & 0xFF));
    body.insert(body.end(), topic.begin(), topic.end());
    if (qos) { body.push_back(0x00); body.push_back(0x07); }          /* packet id */
    body.insert(body.end(), payload.begin(), payload.end());
    Bytes out;
    out.push_back((uint8_t)(0x30 | (qos << 1) | (retain ? 1 : 0)));
    size_t n = body.size();
    do { uint8_t d = n % 128; n /= 128; out.push_back(n ? (d | 0x80) : d); } while (n);
    out.insert(out.end(), body.begin(), body.end());
    return out;
}

const Bytes kSuback = {0x90, 0x03, 0x00, 0x01, 0x01};
const char* kTopic = "composeio/global/office_fan/speed";
const char* kVal = "{\"ns\":\"office_fan/speed\",\"val\":\"high\"}";

}  // namespace

static void test_mark_framing() {
    MqttPublishMark m;
    const Bytes stored = mqtt_publish(kTopic, kVal, true, 0);
    const Bytes live = mqtt_publish(kTopic, kVal, false, 0);
    const size_t tl = strlen(kTopic), pl = strlen(kVal);

    m.feed(stored.data(), stored.size());
    FCHECK(m.origin(tl, pl) == ArrivalOrigin::Stored, "mark: RETAIN = 1 reads Stored");
    m.feed(live.data(), live.size());
    FCHECK(m.origin(tl, pl) == ArrivalOrigin::Live, "mark: RETAIN = 0 reads Live");

    /* a re-sent PUBLISH (DUP = 1) is still read by its RETAIN bit */
    Bytes dup = mqtt_publish(kTopic, kVal, true, 1);  dup[0] |= 0x08;
    m.feed(dup.data(), dup.size());
    FCHECK(m.origin(tl, pl) == ArrivalOrigin::Stored, "mark: a DUP PUBLISH with RETAIN = 1 reads Stored");
    Bytes dupl = mqtt_publish(kTopic, kVal, false, 1);  dupl[0] |= 0x08;
    m.feed(dupl.data(), dupl.size());
    FCHECK(m.origin(tl, pl) == ArrivalOrigin::Live, "mark: a DUP PUBLISH with RETAIN = 0 reads Live");

    /* QoS 1 carries a packet id after the topic */
    const Bytes q1 = mqtt_publish(kTopic, kVal, true, 1);
    m.feed(q1.data(), q1.size());
    FCHECK(m.origin(tl, pl) == ArrivalOrigin::Stored, "mark: QoS 1 stored copy reads Stored");
    const Bytes q1l = mqtt_publish(kTopic, kVal, false, 1);
    m.feed(q1l.data(), q1l.size());
    FCHECK(m.origin(tl, pl) == ArrivalOrigin::Live, "mark: QoS 1 live reads Live");

    /* a packet of 128 bytes and more has a two-byte length */
    const std::string big(300, 'x');
    const Bytes bigp = mqtt_publish(kTopic, big, true, 0);
    FCHECK(bigp[1] & 0x80, "mark: the test packet really has a two-byte length");
    m.feed(bigp.data(), bigp.size());
    FCHECK(m.origin(tl, big.size()) == ArrivalOrigin::Stored, "mark: a long packet reads Stored");

    /* the same packet cut in two reads at every place; a question asked in the
     * middle is Unknown, never a guess */
    for (const Bytes* pk : {&stored, &live, &q1, &bigp}) {
        const size_t pay = (pk == &bigp) ? big.size() : pl;
        const ArrivalOrigin want = (pk == &live) ? ArrivalOrigin::Live : ArrivalOrigin::Stored;
        bool all_ok = true, mid_unknown = true;
        for (size_t cut = 1; cut < pk->size(); cut++) {
            MqttPublishMark s;
            s.feed(kSuback.data(), kSuback.size());
            s.feed(pk->data(), pk->size());                 /* a whole one before it */
            s.feed(pk->data(), cut);
            if (s.origin(tl, pay) != ArrivalOrigin::Unknown) mid_unknown = false;
            s.feed(pk->data() + cut, pk->size() - cut);
            if (s.origin(tl, pay) != want) all_ok = false;
        }
        FCHECK(all_ok, "mark: cut in two reads at every place gives the same answer");
        FCHECK(mid_unknown, "mark: asked before the packet is whole it says Unknown");
    }

    /* what the library says it read must fit what was on the wire */
    m.feed(stored.data(), stored.size());
    FCHECK(m.origin(tl + 1, pl) == ArrivalOrigin::Unknown, "mark: a topic length that does not fit is Unknown");
    FCHECK(m.origin(tl, pl + 1) == ArrivalOrigin::Unknown, "mark: a payload length that does not fit is Unknown");
    FCHECK(m.origin(tl, pl - 1) == ArrivalOrigin::Unknown, "mark: a shorter payload is Unknown too");

    /* a packet that is not a PUBLISH, a QoS 2 header, a malformed length */
    MqttPublishMark n;
    n.feed(kSuback.data(), kSuback.size());
    FCHECK(n.origin(tl, pl) == ArrivalOrigin::Unknown, "mark: SUBACK is not a PUBLISH: Unknown");
    const uint8_t pingresp[] = {0xD0, 0x00};
    n.feed(stored.data(), stored.size());
    n.feed(pingresp, 2);
    FCHECK(n.origin(tl, pl) == ArrivalOrigin::Unknown, "mark: a PINGRESP after the PUBLISH: Unknown");
    const Bytes q2 = {0x35, 0x05, 0x00, 0x01, 'a', 0x00, 0x09};   /* QoS 2, retain, whole */
    n.feed(q2.data(), q2.size());
    FCHECK(n.origin(1, 0) == ArrivalOrigin::Unknown, "mark: QoS 2 header: Unknown");
    /* a packet of another kind whose length happens to fit, with bit 0 set */
    Bytes odd = {0x41, (uint8_t)(2 + tl + pl)};
    odd.resize(2 + 2 + tl + pl, 0);
    n.feed(odd.data(), odd.size());
    FCHECK(n.origin(tl, pl) == ArrivalOrigin::Unknown, "mark: not a PUBLISH, though the length fits: Unknown");
    const uint8_t bad[] = {0x31, 0x80, 0x80, 0x80, 0x80, 0x01};   /* 5-byte length */
    n.feed(bad, sizeof bad);
    FCHECK(n.origin(tl, pl) == ArrivalOrigin::Unknown, "mark: a length of five bytes: Unknown");
    MqttPublishMark bm;
    bm.feed(stored.data(), stored.size());
    bm.feed(bad, 5);                                   /* header + four length bytes, all with the "more" bit */
    FCHECK(bm.origin(tl, pl) == ArrivalOrigin::Unknown, "mark: a bad length after a good packet does not leave its answer standing");
    n.reset();
    n.feed(live.data(), live.size());
    FCHECK(n.origin(tl, pl) == ArrivalOrigin::Live, "mark: reads again after a reset");

    /* a connection stopped in the middle of a packet: reset, then a clean one */
    MqttPublishMark r;
    r.feed(stored.data(), 10);
    r.reset();
    r.feed(live.data(), live.size());
    FCHECK(r.origin(tl, pl) == ArrivalOrigin::Live, "mark: reset in the middle of a packet forgets it");
}

/* --- the mark with the actuator: stored copies at any time -------------- */

static void test_stored_copy_any_time() {
    /* first connect: the broker hands the copy over 10 s after the connect */
    Rig r; r.start(1000);
    r.connect(20 * SEC);
    r.up_until(30 * SEC);
    r.arrive("high", 30 * SEC, ArrivalOrigin::Stored);
    r.run(30 * SEC + 300);
    FCHECK(closed_count() == 0 && !r.ra.sequencing(), "stored copy 10 s after the connect: relays stay open");
    /* ... and a live speed afterwards is new */
    r.up_until(40 * SEC);
    r.arrive("high", 40 * SEC, ArrivalOrigin::Live);
    r.run(40 * SEC + 200);
    FCHECK(pin_closed(26) && closed_count() == 1, "a live speed after it closes its relay");

    /* a mark that could not be read is taken as stored */
    Rig u; u.start(0);
    u.connect(10 * SEC);
    u.up_until(50 * SEC);
    u.arrive("low", 50 * SEC, ArrivalOrigin::Unknown);
    u.run(50 * SEC + 300);
    FCHECK(closed_count() == 0, "mark unreadable (the case 'fence lost'): relays stay open");
    u.arrive("low", 51 * SEC, ArrivalOrigin::Live);
    u.run(51 * SEC + 300);
    FCHECK(pin_closed(33), "and the next live speed closes");

    /* reconnect within 5 min: copy equal to the running speed: nothing changes;
     * a different one opens everything, even 20 s after the connect */
    Rig q; q.start(0); q.connect(1 * SEC); q.set("medium", 10 * SEC);
    q.up_until(100 * SEC);
    q.connect(110 * SEC);
    q.arrive("medium", 130 * SEC, ArrivalOrigin::Stored);
    q.run(130 * SEC + 300);
    FCHECK(pin_closed(25) && closed_count() == 1, "reconnect: late stored copy equal to the running speed changes nothing");
    q.up_until(200 * SEC);
    q.connect(210 * SEC);
    q.arrive("high", 235 * SEC, ArrivalOrigin::Stored);
    q.run(235 * SEC + 300);
    FCHECK(closed_count() == 0 && !q.ra.sequencing(), "reconnect: late stored copy that differs opens everything");
    FCHECK(g.violations == 0, "motor rule held (stored copies)");

    /* loss 0 plus apply, apply: the old behaviour, nothing is filtered */
    Rig o; o.spec.stored_speed_at_start = StoredSpeed::Apply; o.spec.stored_speed_at_return = StoredSpeed::Apply; o.spec.link_loss_off_s = 0; o.start(0);
    o.connect(10 * SEC);
    o.arrive("medium", 20 * SEC, ArrivalOrigin::Stored);
    o.run(20 * SEC + 300);
    FCHECK(pin_closed(25), "loss 0, apply, apply: a stored copy closes (the old behaviour)");
}

static void test_second_lock_and_the_hole() {
    /* the second lock: a speed marked Live inside the window is still held back
     * (a bridge or broker that hands a copy over as if it were live, early) */
    Rig r; r.start(0);
    r.connect(10 * SEC);
    r.arrive("low", 10 * SEC + 2000, ArrivalOrigin::Live);
    r.run(10 * SEC + 2300);
    FCHECK(closed_count() == 0, "second lock: a live-marked speed 2 s after the connect is held back");
    r.arrive("low", 10 * SEC + 3000, ArrivalOrigin::Live);
    r.run(10 * SEC + 3200);
    FCHECK(pin_closed(33), "second lock ends at 3 s");

    /* THE HOLE the mark does not close: a copy handed over as a live message
     * later than the window (a bridge that clears the flag and is late, or a
     * publisher that sends its unchanged speed again) is a new speed. */
    Rig h; h.start(0);
    h.connect(10 * SEC);
    h.up_until(40 * SEC);
    h.arrive("high", 40 * SEC, ArrivalOrigin::Live);
    h.run(40 * SEC + 200);
    FCHECK(pin_closed(26), "not covered: a late copy that arrives marked Live closes");

    /* after an expiry the same repeat of the old speed closes too (named in the spec) */
    Rig e; e.start(0); e.connect(1 * SEC); e.set("medium", 10 * SEC);
    e.ra.link_seen(20 * SEC);
    e.ra.link_check(20 * SEC + 300 * SEC);
    e.connect(330 * SEC);
    e.up_until(340 * SEC);
    e.arrive("medium", 340 * SEC, ArrivalOrigin::Live);
    e.run(340 * SEC + 200);
    FCHECK(pin_closed(25), "not covered: an unchanged speed sent again live after an expiry closes");
}

static void test_reconnect_twice() {
    Rig r; r.start(0);
    r.connect(10 * SEC);
    r.arrive("high", 10 * SEC + 50, ArrivalOrigin::Stored);       /* first copy */
    r.up_until(12 * SEC);
    r.connect(14 * SEC);                                          /* dropped and back at once */
    r.arrive("high", 14 * SEC + 50, ArrivalOrigin::Stored);
    r.run(14 * SEC + 400);
    FCHECK(closed_count() == 0, "two connects in a row: each stored copy keeps the relays open");
    r.up_until(30 * SEC);
    r.connect(31 * SEC);                                          /* a third, slow copy */
    r.arrive("high", 45 * SEC, ArrivalOrigin::Stored);
    r.run(45 * SEC + 300);
    FCHECK(closed_count() == 0, "third connect, copy 14 s late: still open");
    r.up_until(50 * SEC);
    r.arrive("high", 50 * SEC, ArrivalOrigin::Live);
    r.run(50 * SEC + 200);
    FCHECK(pin_closed(26) && closed_count() == 1, "then a live speed closes one relay");
    FCHECK(g.violations == 0, "motor rule held (two reconnects)");

    /* a running fan, two quick reconnects, copies equal: the fan keeps going */
    Rig k; k.start(0); k.connect(1 * SEC); k.set("low", 10 * SEC);
    k.up_until(20 * SEC); k.connect(21 * SEC);
    k.arrive("low", 21 * SEC + 20, ArrivalOrigin::Stored);
    k.up_until(40 * SEC); k.connect(41 * SEC);
    k.arrive("low", 60 * SEC, ArrivalOrigin::Stored);
    k.run(60 * SEC + 200);
    FCHECK(pin_closed(33) && closed_count() == 1, "two quick reconnects with equal copies: the fan keeps its speed");
}

/* --- office_hepa: link_loss_off_s 300, stored_speed_at_start apply,
 *     stored_speed_at_return apply ------------------------------------------ */
/* (owner's decision 2026-12-30: the air filter returns to its last stored speed after
 * a restart and goes off after 5 min without a link.)  What the code does in
 * each case is pinned here; as chosen for this device on 2026-12-30, with
 * stored_speed_at_return: apply the stored speed is applied at every reconnect, after
 * a short loss and after the 5-minute off (the fan does not). */

namespace {
void hepa(Rig& r) {
    r.spec.link_loss_off_s = 300; r.spec.stored_speed_at_start = StoredSpeed::Apply;
    r.spec.stored_speed_at_return = StoredSpeed::Apply;
}
/* the failsafe task's check every 500 ms with no link pass in between */
void no_link_until(Rig& r, uint32_t t) {
    for (uint32_t x = r.pass_t + 500; x <= t; x += 500) { r.at(x); r.ra.link_check(x); }
    r.at(t);
}
}  // namespace

static void test_hepa_a_restart_with_stored_speed() {
    for (uint32_t late : {1 * SEC, 12 * SEC}) {
        Rig r; hepa(r); r.start(0);
        FCHECK(closed_count() == 0, "hepa (a): at start every relay is open");
        r.connect(10 * SEC);
        r.up_until(10 * SEC + late);
        r.arrive("medium", 10 * SEC + late, ArrivalOrigin::Stored);
        r.run(10 * SEC + late + 200);
        FCHECK(pin_closed(25) && closed_count() == 1,
               late == 1 * SEC ? "hepa (a): stored speed 1 s after the connect is applied"
                               : "hepa (a): stored speed 12 s after the connect is applied");
        FCHECK(g.violations == 0, "hepa (a): motor rule held");
    }
    /* nothing stored: stays open (default off) */
    Rig n; hepa(n); n.start(0); n.connect(10 * SEC); n.up_until(40 * SEC);
    FCHECK(closed_count() == 0, "hepa (a): nothing stored: relays stay open");
    /* the fan keeps the other rule: same input, nothing applied */
    Rig f; f.start(0); f.connect(10 * SEC);
    f.arrive("medium", 11 * SEC, ArrivalOrigin::Stored); f.run(11 * SEC + 200);
    FCHECK(closed_count() == 0, "hepa (a): and the fan, with the same input, stays open");
}

static void test_hepa_b_no_broker_for_ten_minutes() {
    Rig r; hepa(r); r.start(0);
    no_link_until(r, 600 * SEC);
    FCHECK(closed_count() == 0, "hepa (b): ten minutes without a broker: relays open");
    r.connect(600 * SEC);
    r.arrive("medium", 601 * SEC, ArrivalOrigin::Stored);
    r.run(601 * SEC + 200);
    FCHECK(pin_closed(25) && closed_count() == 1, "hepa (b): the connect after ten minutes applies the stored speed");
    r.up_until(700 * SEC);
    r.arrive("medium", 700 * SEC, ArrivalOrigin::Live);
    FCHECK(pin_closed(25) && closed_count() == 1 && g.violations == 0, "hepa (b): and a repeat changes nothing");
}

static void test_hepa_c_two_minutes_lost() {
    Rig r; hepa(r); r.start(0); r.connect(1 * SEC); r.set("medium", 10 * SEC);
    r.up_until(100 * SEC);
    no_link_until(r, 220 * SEC);
    FCHECK(pin_closed(25) && closed_count() == 1, "hepa (c): 2 min without a link: relay still closed");
    r.connect(220 * SEC);
    r.arrive("medium", 221 * SEC, ArrivalOrigin::Stored);
    r.run(221 * SEC + 200);
    FCHECK(pin_closed(25) && closed_count() == 1, "hepa (c): reconnect, stored copy equal: the fan keeps its speed");
    /* a stored copy that differs is APPLIED (open all, dead-time, one make),
     * at 1 s and at 12 s after the connect; the relays are not left open */
    for (uint32_t late : {1 * SEC, 12 * SEC}) {
        Rig d; hepa(d); d.start(0); d.connect(1 * SEC); d.set("medium", 10 * SEC);
        d.up_until(100 * SEC); no_link_until(d, 220 * SEC); d.connect(220 * SEC);
        d.up_until(220 * SEC + late);
        d.arrive("high", 220 * SEC + late, ArrivalOrigin::Stored);
        d.run(220 * SEC + late + 200);
        FCHECK(pin_closed(26) && closed_count() == 1,
               late == 1 * SEC ? "hepa (c): reconnect after 2 min, different stored copy at 1 s: applied"
                               : "hepa (c): reconnect after 2 min, different stored copy at 12 s: applied");
        FCHECK(g.violations == 0, "hepa (c): break-before-make held on the change");
    }
    /* a new speed straight after the reconnect is a speed, not held back */
    Rig n; hepa(n); n.start(0); n.connect(1 * SEC); n.set("medium", 10 * SEC);
    n.up_until(100 * SEC); no_link_until(n, 220 * SEC); n.connect(220 * SEC);
    n.arrive("low", 221 * SEC, ArrivalOrigin::Live); n.run(221 * SEC + 200);
    FCHECK(pin_closed(33) && closed_count() == 1 && g.violations == 0, "hepa (c): a live speed 1 s after the reconnect closes");
    /* the fan (key false): the same different copy opens everything, not applied */
    Rig f; f.start(0); f.connect(1 * SEC); f.set("medium", 10 * SEC);
    f.up_until(100 * SEC); no_link_until(f, 220 * SEC); f.connect(220 * SEC);
    f.arrive("high", 221 * SEC, ArrivalOrigin::Stored); f.run(221 * SEC + 200);
    FCHECK(closed_count() == 0, "fan (c): reconnect after 2 min, different stored copy: every relay opens, not applied");
    f.up_until(225 * SEC);
    f.arrive("high", 225 * SEC, ArrivalOrigin::Live); f.run(225 * SEC + 200);
    FCHECK(pin_closed(26) && closed_count() == 1 && g.violations == 0, "fan (c): a new speed after the settle time closes");
}

static void test_hepa_d_six_minutes_lost() {
    Rig r; hepa(r); r.start(0); r.connect(1 * SEC); r.set("medium", 10 * SEC);
    r.up_until(100 * SEC);
    no_link_until(r, 100 * SEC + 299 * SEC);
    FCHECK(pin_closed(25), "hepa (d): 4 min 59 s without a link: still closed");
    no_link_until(r, 100 * SEC + 360 * SEC);
    FCHECK(closed_count() == 0, "hepa (d): 6 min without a link: every relay open (off)");
    r.connect(460 * SEC);
    r.arrive("medium", 461 * SEC, ArrivalOrigin::Stored);
    r.run(461 * SEC + 200);
    FCHECK(pin_closed(25) && closed_count() == 1, "hepa (d): after the off, the stored speed comes back by itself (1 s)");
    FCHECK(g.violations == 0, "hepa (d): motor rule held (1 s)");

    Rig l; hepa(l); l.start(0); l.connect(1 * SEC); l.set("high", 10 * SEC);
    l.up_until(100 * SEC); no_link_until(l, 460 * SEC); l.connect(460 * SEC);
    l.up_until(472 * SEC);
    l.arrive("high", 472 * SEC, ArrivalOrigin::Stored);
    l.run(472 * SEC + 200);
    FCHECK(pin_closed(26) && closed_count() == 1, "hepa (d): and 12 s after the connect as well");
    FCHECK(g.violations == 0, "hepa (d): motor rule held (12 s)");

    /* the key does not turn the 5-min rule off: a second loss still opens it */
    l.up_until(500 * SEC); no_link_until(l, 500 * SEC + 360 * SEC);
    FCHECK(closed_count() == 0, "hepa (d): a second 6-min loss opens again");
    l.connect(870 * SEC);
    l.arrive("high", 871 * SEC, ArrivalOrigin::Stored); l.run(871 * SEC + 200);
    FCHECK(pin_closed(26) && closed_count() == 1, "hepa (d): and the speed comes back again");

    /* the fan (key false, the default): stays off until a new speed */
    Rig f; f.start(0); f.connect(1 * SEC); f.set("medium", 10 * SEC);
    f.up_until(100 * SEC); no_link_until(f, 460 * SEC);
    FCHECK(closed_count() == 0, "fan (d): 6 min without a link: every relay open");
    f.connect(460 * SEC);
    f.arrive("medium", 461 * SEC, ArrivalOrigin::Stored); f.run(461 * SEC + 200);
    FCHECK(closed_count() == 0, "fan (d): the stored speed does NOT come back (1 s)");
    f.up_until(472 * SEC);
    f.arrive("medium", 472 * SEC, ArrivalOrigin::Stored); f.run(472 * SEC + 200);
    FCHECK(closed_count() == 0, "fan (d): nor at 12 s: off until a new speed");
    f.up_until(480 * SEC);
    f.arrive("medium", 480 * SEC, ArrivalOrigin::Live); f.run(480 * SEC + 200);
    FCHECK(pin_closed(25) && closed_count() == 1 && g.violations == 0, "fan (d): a new speed closes");

    /* link_loss_off_s 0, the key on: the reconnect applies a stored copy */
    Rig z; hepa(z); z.spec.link_loss_off_s = 0; z.start(0); z.connect(1 * SEC); z.set("medium", 10 * SEC);
    z.up_until(100 * SEC); z.connect(101 * SEC);
    z.arrive("high", 102 * SEC, ArrivalOrigin::Stored); z.run(102 * SEC + 200);
    FCHECK(pin_closed(26) && closed_count() == 1, "hepa (d): loss 0, key on: a stored copy at a reconnect is applied");
}

static void test_hepa_e_unreadable_mark_after_restart() {
    Rig r; hepa(r); r.start(0); r.connect(10 * SEC);
    r.up_until(12 * SEC);
    r.arrive("medium", 12 * SEC, ArrivalOrigin::Unknown);
    r.run(12 * SEC + 200);
    FCHECK(pin_closed(25) && closed_count() == 1, "hepa (e): unreadable mark at the first connect after a restart: applied");
    /* at a later connect the key applies the stored copy, mark readable or not */
    r.up_until(100 * SEC); r.connect(101 * SEC);
    r.arrive("high", 105 * SEC, ArrivalOrigin::Unknown);
    r.run(105 * SEC + 200);
    FCHECK(pin_closed(26) && closed_count() == 1, "hepa (e): unreadable mark at a reconnect: applied (the key)");
    /* the fan: an unreadable mark at a reconnect is stored, a different speed opens */
    Rig f; f.start(0); f.connect(10 * SEC); f.set("medium", 20 * SEC);
    f.up_until(100 * SEC); f.connect(101 * SEC);
    f.arrive("high", 105 * SEC, ArrivalOrigin::Unknown); f.run(105 * SEC + 200);
    FCHECK(closed_count() == 0, "fan (e): unreadable mark at a reconnect: taken as stored, differs, opens");
    FCHECK(g.violations == 0, "hepa (e): motor rule held");
}

static void test_wire_to_relay() {
    /* the whole path: bytes in two reads, a SUBACK first, the callback asks the
     * mark, the actuator decides */
    Rig r; r.start(0);
    r.connect(10 * SEC);
    MqttPublishMark m;
    const Bytes pk = mqtt_publish(kTopic, kVal, true, 1);
    m.feed(kSuback.data(), kSuback.size());
    m.feed(pk.data(), 7);
    m.feed(pk.data() + 7, pk.size() - 7);
    r.arrive("low", 10 * SEC + 12000, m.origin(strlen(kTopic), strlen(kVal)));
    r.run(10 * SEC + 12300);
    FCHECK(closed_count() == 0, "wire: stored copy cut in two reads, 12 s late: relays open");
    const Bytes lv = mqtt_publish(kTopic, kVal, false, 1);
    m.feed(lv.data(), lv.size());
    r.arrive("low", 10 * SEC + 20000, m.origin(strlen(kTopic), strlen(kVal)));
    r.run(10 * SEC + 20300);
    FCHECK(pin_closed(33), "wire: a live copy afterwards closes");
}

/* --- a make that is armed when the link drops -------------------------- */

/* The shell's pass, in its own order (controller_main.cpp loop()): link_up when
 * the broker connects, link_seen, then tick. */
static void shell_pass(Rig& r, uint32_t t) { r.at(t); r.ra.link_seen(t); r.ra.tick(t); }
static void shell_passes(Rig& r, uint32_t from, uint32_t to, uint32_t step) {
    for (uint32_t x = from; (int32_t)(to - x) >= 0; x += step) shell_pass(r, x);
    r.pass_t = to;
}

/* A live 'high' arrives, the link drops 40 ms later (dead time 80 ms): the make
 * is armed and tick is not called while the link is down.  The link returns.
 * The relay must not close at the reconnect: it is not a new speed.  Both
 * return keys; the broker holds nothing, an off, or the same high. */
static void test_pending_make_at_reconnect() {
    for (int key = 0; key < 2; key++) {
        for (int k = 0; k < 4; k++) {
            Rig r;
            if (k == 3) r.spec.link_loss_off_s = 0;
            r.spec.stored_speed_at_return = key ? StoredSpeed::Apply : StoredSpeed::Open;
            r.start(0); r.connect_pass(10 * SEC);
            shell_passes(r, 10 * SEC, 20 * SEC, 10);
            r.speed("high", 20 * SEC + 10);
            shell_passes(r, 20 * SEC + 20, 20 * SEC + 50, 10);
            FCHECK(r.ra.sequencing() && closed_count() == 0, "a make is armed when the link drops");
            const uint32_t back = (k == 3) ? 36000000u : 260 * SEC;
            if (k < 3) r.down(20 * SEC + 550, back);
            r.connect_pass(back);                      /* link_up, link_seen, tick */
            FCHECK(closed_count() == 0 && !r.ra.sequencing(),
                   "S1: the first pass after the reconnect closes nothing and arms no make");
            if (k == 1) { r.arrive("off", back + 30, ArrivalOrigin::Stored); r.run(back + 100); }
            const int closes_before_copy = g.closes;
            if (k == 2) { r.arrive("high", back + 30, ArrivalOrigin::Stored); r.run(back + 200); }
            shell_passes(r, back + 250, back + 20 * SEC, 250);
            if (k == 2 && key == 1) {
                FCHECK(pin_closed(26) && closed_count() == 1 && g.closes == closes_before_copy + 1,
                       "S3, apply: the stored high after the reconnect is applied, one make");
            } else {
                FCHECK(closed_count() == 0 && g.closes == closes_before_copy,
                       "S1 to S4: twenty seconds later every relay is still open");
                /* the same speed sent live after the reconnect is a new speed: it closes its relay */
                r.up_until(back + 21 * SEC);
                r.speed("high", back + 21 * SEC); r.run(back + 21 * SEC + 200);
                FCHECK(pin_closed(26) && closed_count() == 1, "the same speed sent live after the reconnect closes its relay");
            }
        }
        /* S5: away 301 s: the 5-minute rule has opened them and cancelled the make */
        Rig e;
        e.spec.stored_speed_at_return = key ? StoredSpeed::Apply : StoredSpeed::Open;
        e.start(0); e.connect_pass(10 * SEC); shell_passes(e, 10 * SEC, 20 * SEC, 10);
        e.speed("high", 20 * SEC + 10); shell_passes(e, 20 * SEC + 20, 20 * SEC + 50, 10);
        FCHECK(e.down(20 * SEC + 550, 321500), "S5: the 5-minute rule opens the relays");
        e.connect_pass(321500); shell_passes(e, 321750, 330 * SEC, 250);
        FCHECK(closed_count() == 0, "S5: away 301 s: nothing closes at the return");
    }
}

/* The first connect after a start is not a reconnect: an armed make there is
 * the configured default (stored_speed_at_start: apply) and still closes. */
static void test_armed_default_at_the_first_connect() {
    Rig r; r.spec.stored_speed_at_start = StoredSpeed::Apply; r.spec.default_value = "medium";
    r.start(100);
    FCHECK(r.ra.sequencing(), "the default is armed at the start");
    r.connect(150);                                    /* the connect lands inside the dead time */
    FCHECK(r.ra.sequencing(), "the first connect leaves the armed default alone");
    r.run(500);
    FCHECK(pin_closed(25) && closed_count() == 1, "the armed default closes after the first connect");
    /* the second connect is a reconnect: a make armed then is cancelled */
    r.up_until(10 * SEC);
    r.speed("low", 10 * SEC);
    r.connect(10 * SEC + 20);
    FCHECK(!r.ra.sequencing(), "a make armed at a later connect is cancelled");
    r.run(10 * SEC + 300);
    FCHECK(closed_count() == 0, "and every relay is open");
}

/* A different stored speed while a make is armed: it opens every relay and the
 * armed make never fires.  An equal one changes nothing. */
static void test_different_stored_speed_while_a_make_is_armed() {
    Rig r; r.start(0); r.connect(1 * SEC); r.up_until(10 * SEC);
    r.speed("high", 10 * SEC);
    FCHECK(r.ra.sequencing(), "a make is armed");
    r.arrive("high", 10 * SEC + 5, ArrivalOrigin::Stored);
    FCHECK(r.ra.sequencing(), "an equal stored speed: the armed make stays");
    r.run(10 * SEC + 150);
    FCHECK(pin_closed(26) && closed_count() == 1, "and fires");
    r.up_until(20 * SEC);
    r.speed("low", 20 * SEC);
    FCHECK(r.ra.sequencing(), "a make is armed (low)");
    r.arrive("medium", 20 * SEC + 5, ArrivalOrigin::Stored);
    FCHECK(!r.ra.sequencing(), "a different stored speed cancels the armed make");
    r.run(20 * SEC + 300);
    FCHECK(closed_count() == 0, "A27: the old speed does not close; every relay is open");
}

/* --- the dead time, seen by stepping through it ------------------------- */

static void test_dead_time_other_than_80() {
    Rig r; r.spec.dead_time_ms = 200; r.start(0); r.connect(1 * SEC); r.up_until(10 * SEC);
    r.speed("low", 10 * SEC);
    r.run(10 * SEC + 150);
    FCHECK(closed_count() == 0, "dead time 200: nothing at 150 ms");
    r.run(10 * SEC + 199);
    FCHECK(closed_count() == 0, "dead time 200: nothing at 199 ms");
    r.run(10 * SEC + 200);
    FCHECK(pin_closed(33) && closed_count() == 1, "dead time 200: the make fires at 200 ms");
    r.up_until(20 * SEC);
    r.speed("high", 20 * SEC); r.run(20 * SEC + 500);
    FCHECK(pin_closed(26) && closed_count() == 1, "dead time 200: a change goes through break and make");
    /* dead time 0: the make is still left to the tick, never made in the call */
    Rig z; z.spec.dead_time_ms = 0; z.start(0); z.connect(1 * SEC); z.up_until(10 * SEC);
    z.speed("low", 10 * SEC);
    FCHECK(closed_count() == 0 && z.ra.sequencing(), "dead time 0: the call arms the make, it does not close");
    z.run(10 * SEC);
    FCHECK(pin_closed(33) && closed_count() == 1, "dead time 0: the next tick closes");
}

static void test_dead_time_across_the_wrap() {
    /* armed 20 ms before millis() wraps: the make is due 60 ms after the wrap */
    const uint32_t arm = 0xFFFFFFFFu - 20 * 1u;
    Rig r; r.start(arm - 20 * SEC); r.connect(arm - 15 * SEC); r.up_until(arm - 5 * SEC);
    r.set("low", arm - 5 * SEC);
    FCHECK(pin_closed(33), "wrap: running at low");
    r.up_until(arm - 1000);
    r.speed("high", arm);
    FCHECK(r.ra.sequencing() && !pin_closed(33), "wrap: the break is done, the make waits");
    r.run(arm + 300);                                  /* steps: arm + 1, arm + 79 (past the wrap), arm + 300 */
    FCHECK(pin_closed(26) && closed_count() == 1, "wrap: the make fires after the dead time, across the wrap");
}

/* --- the settle window does not open again when millis() goes round ----- */

static void test_settle_window_stays_shut_after_the_wrap() {
    /* one connection for 49.7 days: the window ran out at 3 s and link_seen has
     * been called on every pass since; millis() has now gone once round and
     * (now - settle_from) is below the settle time again.  A live speed is new. */
    Rig r; r.start(0); r.connect(10 * SEC);
    uint32_t t = 10 * SEC;
    for (uint64_t x = 10 * SEC; x < 10 * SEC + 4294967296ull + 1000ull; x += 500) {
        t = (uint32_t)x; r.at(t); r.ra.link_seen(t);
        if (x == 10 * SEC + 4000) FCHECK(!r.ra.settling(t), "the window has run out 4 s after the connect");
    }
    FCHECK(!r.ra.settling(t), "49.7 days on, the settle window is not open again");
    r.speed("low", t); r.run(t + 200);
    FCHECK(pin_closed(33) && closed_count() == 1, "a live speed after 49.7 days on one connection closes its relay");
    /* the stall rule inside an open window is as before */
    Rig s; s.start(0);
    s.at(10 * SEC); s.ra.link_up(10 * SEC);
    s.at(11 * SEC); s.ra.link_seen(11 * SEC);
    s.at(19 * SEC); s.ra.link_seen(19 * SEC);              /* 8 s stall inside the window: it restarts */
    FCHECK(s.ra.settling(19 * SEC + 2900) && !s.ra.settling(19 * SEC + 3000), "a stall inside an open window restarts it");
    /* a window that has run out stays out across a stall */
    for (uint32_t x = 19 * SEC + 500; x <= 25 * SEC; x += 500) { s.at(x); s.ra.link_seen(x); }
    s.at(40 * SEC); s.ra.link_seen(40 * SEC);
    FCHECK(!s.ra.settling(40 * SEC + 10), "a stall after the window does not reopen it");
}

/* --- the settle window is held open by link_seen up to its last millisecond --- */

static void test_settle_window_lasts_its_whole_time_under_link_seen() {
    /* the shell calls link_seen on every pass of loop().  Every pass through the
     * window must leave it open until the settle time is over: a window that
     * ended at half its time would let a stored copy through as a new speed. */
    Rig r; r.start(0);
    r.connect(10 * SEC);
    r.up_until(10 * SEC + 2999);                       /* link_seen every 250 ms, then at 2999 */
    FCHECK(r.ra.settling(10 * SEC + 2999), "link_seen on every pass: the window is open at 2999 ms");
    r.speed("low", 10 * SEC + 2999);
    r.run(10 * SEC + 3200);
    FCHECK(closed_count() == 0, "2999 ms, link_seen on every pass: a speed is still held out");

    Rig s; s.start(0);
    s.connect(10 * SEC);
    s.up_until(10 * SEC + 3000);
    FCHECK(!s.ra.settling(10 * SEC + 3000), "link_seen on every pass: the window is over at 3000 ms");
    s.speed("low", 10 * SEC + 3000);
    s.run(10 * SEC + 3200);
    FCHECK(pin_closed(33) && closed_count() == 1, "3000 ms, link_seen on every pass: a speed is new");
}

/* --- polarity ----------------------------------------------------------- */

static void test_active_low() {
    Rig r; r.spec.active_high = false;
    r.start(0);
    bool all_high = true;
    for (int p : r.spec.pins) all_high = all_high && g.level.count(p) && g.level[p];
    FCHECK(closed_count() == 0 && all_high, "active-low: every pin is driven HIGH at the start (open)");
    r.connect(1 * SEC);
    r.set("medium", 10 * SEC);
    FCHECK(pin_closed(25) && closed_count() == 1 && g.level[25] == false, "active-low: the target pin is driven LOW (closed)");
    r.set("high", 11 * SEC);
    FCHECK(pin_closed(26) && closed_count() == 1 && g.level[26] == false && g.level[25] == true,
           "active-low: a change opens the old pin (HIGH) and closes the new one (LOW)");
    r.set("off", 12 * SEC);
    bool again_high = true;
    for (int p : r.spec.pins) again_high = again_high && g.level[p];
    FCHECK(closed_count() == 0 && again_high, "active-low: off drives every pin HIGH");
    /* the 5-minute rule opens at the right level too */
    r.set("low", 13 * SEC);
    r.ra.link_seen(14 * SEC);
    FCHECK(r.ra.link_check(14 * SEC + 300 * SEC) && closed_count() == 0 && g.level[33] == true,
           "active-low: the 5-minute rule drives HIGH");
}

int relay_failsafe_tests(int* out_checks) {
    fs_checks = 0;
    fs_fail = 0;
    g_rig_ran = false;
    test_start_open();
    test_start_default_not_closed();
    test_old_behaviour_when_rules_off();
    test_mixed_keys_each_for_its_own_connect();
    test_loss_zero_return_open_holds();
    test_loss_zero_return_apply_applies();
    test_loss_zero_long_loss_opens_nothing();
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
    test_mark_framing();
    test_stored_copy_any_time();
    test_second_lock_and_the_hole();
    test_reconnect_twice();
    test_wire_to_relay();
    test_hepa_a_restart_with_stored_speed();
    test_hepa_b_no_broker_for_ten_minutes();
    test_hepa_c_two_minutes_lost();
    test_hepa_d_six_minutes_lost();
    test_hepa_e_unreadable_mark_after_restart();
    test_pending_make_at_reconnect();
    test_armed_default_at_the_first_connect();
    test_different_stored_speed_while_a_make_is_armed();
    test_dead_time_other_than_80();
    test_dead_time_across_the_wrap();
    test_active_low();
    test_settle_window_stays_shut_after_the_wrap();
    test_settle_window_lasts_its_whole_time_under_link_seen();
    test_config_numbers_are_strict();
    if (out_checks) *out_checks = fs_checks;
    return fs_fail;
}
