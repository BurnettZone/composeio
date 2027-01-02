// bus_binding_nvs_host.cpp: host test of the bus binding command as the display runs it (env native_bus_binding_nvs).
//
// bus_binding.cpp and bus_binding_core.cpp are compiled unchanged, against a stand-in for the flash store
// (test/nvs_stubs/nvs_sim.cpp).  The core's decisions are tested by native_bus_binding; this tests what only the
// command path and the trial's own stores do: they write the store, ask for the restart, answer on the bus, take the
// one-at-a-time flag, and how deep the command goes on the stack.  Every check of a failed or cut store ends with a real
// next boot (the store is read by the code itself, after a power cycle of everything in RAM).  A green run says nothing
// about the real flash library, the real stack of the MQTT task, or a restart on a board.
//
// The whole run takes about 85 seconds (the generated orders, 716,656 runs, about 36 s; the gap runs, 1,190,288, about 50 s)
// on one macOS machine, one part after another.  The parts can run at the same time, each in its own process (four at a
// time: about 40 seconds):
//   pio run -e native_bus_binding_nvs
//   .pio/build/native_bus_binding_nvs/program              everything
//   .pio/build/native_bus_binding_nvs/program cases        the checks that are not generated
//   .pio/build/native_bus_binding_nvs/program orders       the orders of up to four events
//   .pio/build/native_bus_binding_nvs/program gaps N       the gap runs from start N (0 to 7)
//   .pio/build/native_bus_binding_nvs/program keep N       a command that stops half way keeps the old binding (branch 0 to 2)
// Each must print "0 failed" and exit 0.  In a build with address or undefined-behaviour checks the stack-depth check skips
// itself and says so (its frames are larger there).
#include <cstdio>
#include <unistd.h>
#include <fcntl.h>
#include <cstring>
#include <cstdlib>
#include <functional>
#include <map>
#include <string>
#include <vector>
#include <cstdint>

#include "bus_binding.h"
#include "bus_binding_core.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "nvs_sim.h"

int g_host_log_error_count = 0;
int g_host_log_warn_count = 0;

static const char* ID = "test-board-1";
static const char* NS_DEV = "_device/test-board-1/bus";
static const char* NS_ALL = "_device/broadcast/bus";
static const char* TIER_NS = "composeio";
static const char* LINE_ALPHA =
    "bus=alpha mqtt=mqtt://192.0.2.20:1883 store=http://192.0.2.20:8420 docs=http://192.0.2.20:8420 confirm=120";
static const char* LINE_BETA =
    "bus=beta mqtt=mqtt://192.0.2.30:1883 store=http://192.0.2.30:8420 docs=http://192.0.2.30:8420 confirm=120";
static const char* LINE_GAMMA =
    "bus=gamma mqtt=mqtt://192.0.2.40:1883 store=http://192.0.2.40:8420 docs=http://192.0.2.40:8420 confirm=120";
static const char* LINE_DELTA =
    "bus=delta mqtt=mqtt://192.0.2.50:1883 store=http://192.0.2.50:8420 docs=http://192.0.2.50:8420 confirm=120";
static const char* LINE_PARTIAL = "bus=gamma store=http://192.0.2.99:8420";
static const char* A_MQTT = "mqtt://192.0.2.20:1883";
static const char* B_MQTT = "mqtt://192.0.2.30:1883";
static const char* A_STORE = "http://192.0.2.20:8420";
static const char* B_STORE = "http://192.0.2.30:8420";
static const uint64_t WINDOW_US = 120ULL * 1000000ULL;        // the window the test boots with
static const uint64_t RETRY_US = 30ULL * 1000000ULL;          // a revert that could not be stored is tried again after this
static const uint64_t LOOK_AGAIN_US = 1ULL * 1000000ULL;      // a revert that finds the store busy looks again after this

static int g_reboots = 0;
static std::string g_status[64];
static int g_nstatus = 0;
static std::vector<std::function<void()>> g_hooks;   // each answer published runs the next of these (a second task getting in)
static bool g_nested_handled = false;

static std::function<void()> g_on_reboot;   // runs once, at the restart (a second task getting in after the answer)
static std::function<void()> g_on_every_reboot;   // runs at every restart, before g_on_reboot (the store as it was when it was asked)
static void reboot_rec(void) {
    g_reboots++;
    if (g_on_every_reboot) g_on_every_reboot();
    if (g_on_reboot) {
        std::function<void()> h = g_on_reboot;
        g_on_reboot = nullptr;
        h();
    }
}
static void publish_rec(const char* ns, const char* v) {
    // only the answers (`_device/<id>/status`) are recorded and give the hooks their turn: the tick's announce word and confirm
    // echo are periodic traffic, not a writer's answer
    if (!strstr(ns, "/status")) return;
    if (g_nstatus < 64) g_status[g_nstatus++] = std::string(ns) + " = " + v;
    if (!g_hooks.empty()) {
        std::function<void()> h = g_hooks.front();
        g_hooks.erase(g_hooks.begin());
        h();
    }
}
static int said_n(const char* needle) {
    int n = 0;
    for (int i = 0; i < g_nstatus; i++)
        if (g_status[i].find(needle) != std::string::npos) n++;
    return n;
}
static bool said(const char* needle) { return said_n(needle) > 0; }
static std::string last_answer() { return g_nstatus ? g_status[g_nstatus - 1] : std::string(); }

static int store_failures() { NvsSimStats a = nvs_sim_stats(); return a.failed_sets + a.failed_erases + a.failed_commits; }
static int g_fail = 0, g_pass = 0;
static void check(bool ok, const char* what) {
    if (ok) g_pass++; else { g_fail++; printf("  FAIL: %s\n", what); }
}

// A power-on: the store keeps what was written, everything in RAM is new.
static void boot() {
    nvs_sim_power_cycle();
    bus_binding_reset();
    bus_binding_set_reboot(reboot_rec);
    bus_binding_boot_init(ID, 120);
    bus_binding_control_init(ID, publish_rec);
}
static void fresh(size_t cache_bytes) {
    nvs_sim_reset(6);
    nvs_flash_init();
    if (cache_bytes) nvs_sim_fill_blob(TIER_NS, "config.text", cache_bytes);
    g_reboots = 0; g_nstatus = 0; g_hooks.clear(); g_on_reboot = nullptr; g_on_every_reboot = nullptr; g_nested_handled = false;
    boot();
}
static void clear_answers() { g_nstatus = 0; g_reboots = 0; g_hooks.clear(); g_on_reboot = nullptr; g_on_every_reboot = nullptr; }
static bool command(const char* ns, const char* line) { return bus_binding_on_bus_value(ns, 2, 0, false, line); }

// The two settings of the one glue file.  Default (env native_bus_binding_nvs): the display's, the timer's task reverts and
// publishes.  BUS_BINDING_TEST_SEAM_ARDUINO (env native_bus_binding_nvs_arduino, which compiles the controllers' own shim,
// firmware/reactive_core/src/bus_binding_glue_canonical.cpp): the elapsed window is taken by bus_binding_tick(), which publishes;
// the timer's task takes it only if the tick has not, after 90 seconds, and then does not publish.
#ifdef BUS_BINDING_TEST_SEAM_ARDUINO
static const bool ARDUINO_SEAM = true;
#else
static const bool ARDUINO_SEAM = false;
#endif
static uint32_t g_now_ms = 1000;
// The window ends, or a retry or a look-again comes: the timer fires.  Where the tick runs the revert, the next pass of loop()
// (the tick) takes the elapsed window and does the work, on the loop task.
static bool timer_fire() {
    bool f = nvs_sim_timer_fire();
    if (f && ARDUINO_SEAM) bus_binding_tick(g_now_ms += 1000);
    return f;
}
// Another task gets in, with no pass of loop() in between: the timer's task alone.  In the Arduino setting its first call
// offers the window to the tick and arms the grace, its second call (the tick never came) takes the window itself.
static void timer_task_fire() {
    if (!ARDUINO_SEAM) { nvs_sim_timer_fire(); return; }
    nvs_sim_timer_fire();
    if (nvs_sim_timer_armed()) nvs_sim_timer_fire();
}

// The state a tier's record would be read as, by the code itself: after a restart the active source is 1 (compiled
// address), 2 (stored per-device), 3 (stored global).
static void restart_and_report(unsigned* source, bool* trial) {
    boot();
    *source = bus_binding_active_source();
    *trial = bus_binding_active_is_trial();
}
// Take a trial through its confirmation, so the tier holds a confirmed record.
static void confirm_alpha(const char* ns = NS_DEV) {
    command(ns, LINE_ALPHA);
    boot();                                          // the restart onto the trial
    bus_binding_note_store_vacuous("bus");
    bus_binding_note_echo(bus_binding_trial_seq());
    clear_answers();
}

static void case_adopt_with_room() {
    printf("-- the command with room in the store\n");
    fresh(4539);
    check(bus_binding_active_source() == 1 && !bus_binding_active_is_trial(), "before: the compiled address");
    check(command(NS_DEV, LINE_ALPHA), "the command is taken as a binding command");
    check(g_reboots == 1, "one restart asked");
    check(said("trial"), "the answer says trial");
    unsigned src; bool trial;
    restart_and_report(&src, &trial);
    check(src == 2 && trial, "after the restart the stored trial is the active binding");
    check(strcmp(bus_binding_active_mqtt(), "mqtt://192.0.2.20:1883") == 0, "the stored broker address is the one sent");
}

static void expect_not_stored(const char* what, unsigned want_source_after) {
    check(g_reboots == 0, what);
    check(said("not stored"), "the answer says it was not stored");
    check(!said("trial"), "the answer does not say trial");
    check(!said("cached"), "the answer does not say cached");
    // (was: no state key is left.  A command that stops keeps the old binding and does not erase: what a stop leaves is `state`
    // Reverting at most, which reads as the binding before, here none; the restart below is the check that the tier reads as before)
    uint32_t st_left = 0;
    // (was: absent or Reverting; a failed commit puts `state` back to Empty over a tier that read as none)
    check(!nvs_sim_get_num(TIER_NS, "bus.d.state", &st_left) || st_left == 0 || st_left == 3 || want_source_after != 1, "the tier holds no record, or one that reads as the binding before (state absent, Empty or reverting)");
    unsigned src; bool trial;
    restart_and_report(&src, &trial);
    check(src == want_source_after && !trial, "after a restart the board is on the address it had");
}

static void case_store_full() {
    printf("-- the store is full: nothing fits\n");
    fresh(20096);
    check(nvs_sim_free_entries() == 0, "setup: no free entry");
    command(NS_DEV, LINE_ALPHA);
    expect_not_stored("no restart when the first write fails", 1);
}
static void case_store_nearly_full() {
    printf("-- the store is nearly full: a record is half written\n");
    fresh(19400);
    check(nvs_sim_free_entries() > 0 && nvs_sim_free_entries() < 40, "setup: a few free entries, not enough for a record");
    command(NS_DEV, LINE_ALPHA);
    check(nvs_sim_stats().sets > 0 && nvs_sim_stats().failed_sets > 0, "setup: some keys were written and then one failed");
    expect_not_stored("no restart when a write fails half way", 1);
}
static void case_write_fails_midway() {
    printf("-- a write fails after five keys\n");
    fresh(0);
    nvs_sim_fail_after_sets(5);
    command(NS_DEV, LINE_ALPHA);
    check(nvs_sim_stats().sets == 5, "setup: five keys were written");
    check(nvs_sim_stats().failed_sets == 1, "after the failure nothing more was written");
    expect_not_stored("no restart", 1);
}
static void case_each_write_fails() {
    printf("-- each one of the fourteen writes fails in turn\n");
    for (int n = 0; n < 14; n++) {
        fresh(0);
        nvs_sim_fail_after_sets(n);
        command(NS_DEV, LINE_ALPHA);
        char what[80];
        snprintf(what, sizeof(what), "write %d fails: no restart", n + 1);
        expect_not_stored(what, 1);
    }
}
static void case_power_cut() {
    printf("-- the power goes while a stored binding is being changed (the old binding stays whole)\n");
    fresh(0);
    confirm_alpha();
    int before = nvs_sim_stats().sets;
    command(NS_DEV, LINE_BETA);
    int total = nvs_sim_stats().sets - before;
    check(total == 11, "setup: changing alpha to beta writes the eleven keys that differ (four of prev, state reverting, seq, four of cur, state)");
    for (int n = 0; n < total; n++) {
        fresh(0);
        confirm_alpha();
        nvs_sim_cut_after_sets(n);
        command(NS_DEV, LINE_BETA);
        unsigned src; bool trial;
        restart_and_report(&src, &trial);
        char what[100];
        snprintf(what, sizeof(what), "cut after %d writes: the tier still reads as alpha, confirmed, whole", n);
        check(src == 2 && !trial && strcmp(bus_binding_active_mqtt(), A_MQTT) == 0 && strcmp(bus_binding_active_name(), "alpha") == 0, what);
    }
}
static void case_erase_fails() {
    printf("-- erases fail: a command erases nothing, so it is stored as if they worked\n");
    // (was: the old state key cannot be erased, so nothing is written and the command is not stored.  The command no longer erases
    // anything; a store whose erases fail stores it, and no erase is asked.)
    for (int once = 0; once < 2; once++) {
        fresh(0);
        confirm_alpha();
        NvsSimStats before = nvs_sim_stats();
        if (once) nvs_sim_fail_one_erase(); else nvs_sim_fail_erase(true);
        command(NS_DEV, LINE_BETA);
        check(nvs_sim_stats().erases == before.erases && nvs_sim_stats().failed_erases == before.failed_erases, "no erase was asked");
        check(nvs_sim_stats().sets > before.sets, "the keys were written");
        check(g_reboots == 1 && said("trial"), "the trial is stored and the board restarts onto it");
        nvs_sim_clear_faults();
        unsigned src; bool trial;
        restart_and_report(&src, &trial);
        check(src == 2 && trial && strcmp(bus_binding_active_mqtt(), B_MQTT) == 0, "the next start is the trial of beta");
    }
}
static void case_commit_fails() {
    printf("-- the commit fails\n");
    fresh(0);
    nvs_sim_fail_commit(true);
    command(NS_DEV, LINE_ALPHA);
    expect_not_stored("no restart when the commit fails", 1);
}

static void case_change_fails_midway() {
    printf("-- a stored binding is changed and the write fails half way\n");
    fresh(0);
    confirm_alpha();
    check(bus_binding_active_source() == 2 && !bus_binding_active_is_trial(), "setup: alpha is stored and confirmed");
    nvs_sim_fail_after_sets(5);
    command(NS_DEV, LINE_BETA);
    check(g_reboots == 0, "no restart");
    check(said("not stored"), "the answer says it was not stored");
    unsigned src; bool trial;
    restart_and_report(&src, &trial);
    // (was: the half-written tier read as no record and the board was on the compiled address.  Now the old binding stays whole.)
    check(!(src == 2 && trial), "no trial with holes in it is read after the restart");
    check(src == 2 && !trial, "the half-written tier reads as the binding it held: alpha, confirmed");
    check(strcmp(bus_binding_active_mqtt(), A_MQTT) == 0 && strcmp(bus_binding_active_name(), "alpha") == 0, "the broker address is alpha's, not a mix");
}

static void case_cache_branch() {
    printf("-- a broadcast command while the per-device record is in force: cached\n");
    fresh(0);
    confirm_alpha();
    command(NS_ALL, LINE_BETA);
    check(g_reboots == 0, "no restart for a cached binding");
    check(said("cached"), "the answer says cached");
    check(nvs_sim_has(TIER_NS, "bus.g.state"), "the global record is in the store");

    fresh(0);
    confirm_alpha();
    nvs_sim_fail_after_sets(3);
    command(NS_ALL, LINE_BETA);
    check(!said("cached"), "nothing was written: the answer does not say cached");
    check(said("not stored"), "the answer says it was not stored");
    check(!nvs_sim_has(TIER_NS, "bus.g.state"), "no global state key is left");
    check(g_reboots == 0, "no restart");
}

static void case_busy_flag() {
    printf("-- one command at a time, and a third command after a busy one\n");
    fresh(0);
    g_hooks.push_back([]() { g_nested_handled = command(NS_DEV, LINE_BETA); });          // from inside the first answer
    g_hooks.push_back([]() { command(NS_ALL, "bus=delta store=http://192.0.2.77:8420"); });   // from inside the answer "busy"
    g_on_reboot = []() { command(NS_ALL, "bus=delta store=http://192.0.2.78:8420"); };       // after the busy one has returned
    command(NS_DEV, LINE_ALPHA);
    check(g_nested_handled, "the second command is taken as a binding command");
    check(said_n("bus REFUSED: busy") == 3, "the second command and both later ones are answered busy");
    check(!nvs_sim_has(TIER_NS, "bus.g.state"), "the later commands stored nothing");
    unsigned src; bool trial;
    restart_and_report(&src, &trial);
    check(src == 2 && trial && strcmp(bus_binding_active_mqtt(), A_MQTT) == 0,
          "the first command completed intact (alpha), not mixed with the others");
}

// After each way out of a command, the next one is not turned away as busy.
static void next_is_not_busy(const char* after) {
    clear_answers();
    bus_binding_on_bus_value(NS_DEV, 0, 0, false, "");
    char what[120];
    snprintf(what, sizeof(what), "a command after %s is not answered busy", after);
    check(said("non-string") && !said("busy"), what);
    clear_answers();
}
static void case_flag_cleared_on_every_exit() {
    printf("-- the flag is given back on every way out\n");
    fresh(0);
    bus_binding_on_bus_value(NS_DEV, 0, 0, false, "");   next_is_not_busy("a value that is not a string");
    command(NS_DEV, "mqtt=banana");                       next_is_not_busy("a refused line");
    command(NS_DEV, "bus=x store=");                      next_is_not_busy("a refused line (empty value)");
    command(NS_DEV, LINE_ALPHA);                          next_is_not_busy("a trial that was armed");
    boot();
    bus_binding_note_store_vacuous("bus");
    bus_binding_note_echo(bus_binding_trial_seq());
    clear_answers();
    command(NS_DEV, LINE_ALPHA);                          next_is_not_busy("the same value again");
    command(NS_ALL, LINE_BETA);                           next_is_not_busy("a cached binding");
    nvs_sim_fail_after_sets(2);
    command(NS_ALL, LINE_PARTIAL);                        next_is_not_busy("a store that failed");
    command("_device/other/bus", LINE_ALPHA);             // not ours: not taken, flag untouched
    next_is_not_busy("a name that is not ours");
}

static void case_scratch_is_cleared() {
    printf("-- nothing of an earlier command is read by the next\n");
    fresh(0);
    confirm_alpha();                                  // the per-device record holds alpha, with its own docs address
    command(NS_ALL, LINE_PARTIAL);                    // a partial command to the global tier: merged onto the compiled address
    std::string v;
    check(nvs_sim_get_str(TIER_NS, "bus.g.mqtt", &v) && v == "mqtt://192.0.2.10:1883",
          "the global record has the compiled broker address, not alpha's");
    check(nvs_sim_get_str(TIER_NS, "bus.g.store", &v) && v == "http://192.0.2.99:8420", "and the store address that was sent");
    check(nvs_sim_get_str(TIER_NS, "bus.g.docs", &v) && v == "http://192.0.2.10:8420", "and the compiled docs address, not alpha's");
}

// ---------------------------------------------------------------------------------------------------------------------
// The stores of a trial's own end: the confirm and the revert.  The rule: the board says what was stored, and a store
// that fails never makes it leave the binding it is running on.  Each case below ends with a real next boot.
// ---------------------------------------------------------------------------------------------------------------------

// The board is running a trial of beta over a confirmed alpha (the store plane not required: the echo alone confirms).
// With history, the tier has three reverts of gamma behind it, so that confirm and revert have more keys to change.
static void setup_trial(bool history, const char* ns = NS_DEV) {
    fresh(0);
    confirm_alpha(ns);
    if (history) {
        for (int i = 0; i < 3; i++) {
            command(ns, LINE_GAMMA);      // armed: restart onto the trial
            boot();
            timer_fire();             // the window ends: reverted
            boot();
        }
    }
    command(ns, LINE_BETA);
    boot();
    bus_binding_note_store_vacuous("bus");
    clear_answers();
    nvs_sim_log_clear();
}
static void echo() { bus_binding_note_echo(bus_binding_trial_seq()); }
static int stored_state() {
    uint32_t v;
    return nvs_sim_get_num(TIER_NS, "bus.d.state", &v) ? (int)v : -1;   // -1: no state key; 1 confirmed; 2 trial
}
static std::string sets_logged() {   // the keys written since setup, in order, without the tier letter
    std::string out;
    for (size_t i = 0; i < nvs_sim_log_size(); i++) {
        std::string e = nvs_sim_log_entry(i);
        if (e.compare(0, 4, "set ") != 0) { out += "[" + e + "] "; continue; }
        out += e.substr(10) + " ";
    }
    return out;
}

struct NextBoot { unsigned src; bool trial; std::string mqtt, store, name; bool timer; uint64_t delay; };
static NextBoot next_boot() {
    boot();
    NextBoot b;
    b.src = bus_binding_active_source();
    b.trial = bus_binding_active_is_trial();
    b.mqtt = bus_binding_active_mqtt();
    b.store = bus_binding_active_store();
    b.name = bus_binding_active_name();
    b.timer = nvs_sim_timer_armed();
    b.delay = nvs_sim_timer_delay_us();
    return b;
}
static bool is_a(const NextBoot& b) { return b.mqtt == A_MQTT && b.store == A_STORE && b.name == "alpha"; }
static bool is_b(const NextBoot& b) { return b.mqtt == B_MQTT && b.store == B_STORE && b.name == "beta"; }
// every field is alpha's or beta's, never a third value
static bool is_a_or_b_fields(const NextBoot& b) {
    return (b.mqtt == A_MQTT || b.mqtt == B_MQTT) && (b.store == A_STORE || b.store == B_STORE) &&
           (b.name == "alpha" || b.name == "beta");
}

// --- the confirm ---------------------------------------------------------------------------------------------------
static void case_confirm_writes_only_what_changes() {
    printf("-- a confirm writes only the keys that change, the state key last\n");
    setup_trial(false);
    echo();
    check(sets_logged() == "state ", "a trial that came straight from a confirmed binding: only the state key is written");
    check(said_n("confirmed") == 1 && g_reboots == 0, "answered confirmed once, no restart");
    check(!nvs_sim_timer_armed() && nvs_sim_timer_stops() >= 1, "the revert timer is stopped");
    NextBoot b = next_boot();
    check(b.src == 2 && !b.trial && is_b(b) && !b.timer, "next boot: beta, confirmed, no trial, no timer");

    setup_trial(true);
    echo();
    check(sets_logged() == "reverts deny tfp why state ",
          "a trial with three reverts behind it: the four bookkeeping keys that change, then the state key last");
    check(said_n("confirmed") == 1, "answered confirmed once");
    b = next_boot();
    check(b.src == 2 && !b.trial && is_b(b), "next boot: beta, confirmed");
}

static void expect_confirm_not_stored(const char* what, bool commit_only) {
    char w[160];
    snprintf(w, sizeof(w), "%s: not answered confirmed", what);        check(!said("confirmed"), w);
    snprintf(w, sizeof(w), "%s: answered confirm not stored, once", what); check(said_n("bus REFUSED: confirm not stored (nvs)") == 1, w);
    snprintf(w, sizeof(w), "%s: no restart asked", what);               check(g_reboots == 0, w);
    snprintf(w, sizeof(w), "%s: the revert timer is stopped (the planes held; a failed store is not a failed trial)", what);
    check(!nvs_sim_timer_armed(), w);
    snprintf(w, sizeof(w), "%s: the board still runs the trial (its announcement says trial, or refused while the record still holds a latch)", what);
    unsigned st = (bus_binding_announce_word() >> 12) & 0xF;
    check(bus_binding_active_is_trial() && (st == 2 || st == 4), w);
    snprintf(w, sizeof(w), "%s: the stored state key is %s", what, commit_only ? "confirmed (every write reached the store)" : "still trial");
    check(stored_state() == (commit_only ? 1 : 2), w);
}
static void case_confirm_store_fails(bool history) {
    printf("-- a confirm whose store fails (history=%d): every write failing, or the power cut, at every step\n", (int)history);
    setup_trial(history);
    echo();
    int total = (int)nvs_sim_log_size();
    check(total == (history ? 5 : 1), "setup: the number of writes of a clean confirm");
    for (int mode = 0; mode < 2; mode++) {          // 0: the write fails and stays failing; 1: the power is cut
        for (int n = 0; n < total; n++) {
            setup_trial(history);
            if (mode == 0) nvs_sim_fail_after_sets(n); else nvs_sim_cut_after_sets(n);
            echo();
            char what[100];
            snprintf(what, sizeof(what), "%s at write %d", mode ? "cut" : "failing", n + 1);
            expect_confirm_not_stored(what, false);
            NextBoot b = next_boot();
            snprintf(what, sizeof(what), "%s at write %d: next boot on beta, per-device tier, a trial again with its window", mode ? "cut" : "failing", n + 1);
            check(b.src == 2 && b.trial && is_b(b) && b.timer && b.delay == WINDOW_US, what);
        }
    }
}
static void case_confirm_commit_fails() {
    printf("-- a confirm whose commit fails\n");
    for (int history = 0; history < 2; history++) {
        setup_trial(history != 0);
        nvs_sim_fail_commit(true);
        echo();
        expect_confirm_not_stored("commit fails", true);
        nvs_sim_fail_commit(false);
        NextBoot b = next_boot();
        check(b.src == 2 && !b.trial && is_b(b) && !b.timer, "next boot: beta, confirmed (every write had reached the store)");

        // the power cut at the commit: every write is in, the commit is not
        setup_trial(history != 0);
        nvs_sim_cut_at_commit();
        echo();
        expect_confirm_not_stored("power cut at the commit", true);
        b = next_boot();
        check(b.src == 2 && !b.trial && is_b(b) && !b.timer, "next boot: beta, confirmed");
    }
}
static void case_confirm_is_tried_again() {
    printf("-- a confirm that could not be stored is tried again at the next echo, and ends as a clean confirm\n");
    for (int history = 0; history < 2; history++) {
        setup_trial(history != 0);
        echo();
        std::string clean = nvs_sim_dump(TIER_NS);
        for (int n = 0; n < (history ? 5 : 1); n++) {
            setup_trial(history != 0);
            nvs_sim_fail_after_sets(n);
            echo();
            echo();
            check(said_n("bus REFUSED: confirm not stored (nvs)") == 1, "two echoes, still failing: said once");
            check(!said("confirmed"), "still not answered confirmed");
            nvs_sim_fail_after_sets(-1);
            echo();
            check(said_n("confirmed") == 1, "after the store works: answered confirmed, once");
            check(nvs_sim_dump(TIER_NS) == clean, "the tier ends exactly as after a confirm that never failed");
            check(!nvs_sim_timer_armed(), "the timer stays stopped");
            size_t sets = (size_t)nvs_sim_stats().sets;
            echo();
            check((size_t)nvs_sim_stats().sets == sets && said_n("confirmed") == 1, "a later echo does nothing: no write, no second answer");
            NextBoot b = next_boot();
            check(b.src == 2 && !b.trial && is_b(b), "next boot: beta, confirmed");
        }
        // one transient fault: the first write fails, the retry works
        setup_trial(history != 0);
        nvs_sim_fail_one_set(0);
        echo();
        check(!said("confirmed") && said("confirm not stored"), "one write failing once: not confirmed yet");
        echo();
        check(said_n("confirmed") == 1 && nvs_sim_dump(TIER_NS) == clean, "the next echo confirms, the tier is complete");
    }
}
static void case_confirm_needs_no_erase() {
    printf("-- the confirm and the revert never erase: a store that cannot erase still confirms\n");
    setup_trial(false);
    nvs_sim_fail_erase(true);
    NvsSimStats before = nvs_sim_stats();
    echo();
    check(said_n("confirmed") == 1 && nvs_sim_stats().erases == before.erases && nvs_sim_stats().failed_erases == before.failed_erases,
          "confirm: answered confirmed, no erase tried");
    setup_trial(false);
    nvs_sim_fail_erase(true);
    before = nvs_sim_stats();
    timer_fire();
    check(said("REVERTED") && g_reboots == 1 && nvs_sim_stats().erases == before.erases && nvs_sim_stats().failed_erases == before.failed_erases,
          "revert: reverted and restarted, no erase tried");
    nvs_sim_fail_erase(false);
}
static void case_confirm_record_gone() {
    printf("-- a confirm with no record to confirm is not answered confirmed\n");
    setup_trial(false);
    nvs_sim_erase_key(TIER_NS, "bus.d.state");
    echo();
    check(!said("confirmed") && said_n("bus REFUSED: confirm not stored (nvs)") == 1 && g_reboots == 0, "not confirmed, said so once");
    check(!nvs_sim_timer_armed(), "the timer is stopped");
}

// --- the revert ----------------------------------------------------------------------------------------------------
static void expect_revert_not_stored(const char* what) {
    char w[160];
    snprintf(w, sizeof(w), "%s: not answered reverted", what);           check(!said("REVERTED"), w);
    snprintf(w, sizeof(w), "%s: answered revert not stored, once", what); check(said_n("bus REFUSED: revert not stored (nvs)") == 1, w);
    snprintf(w, sizeof(w), "%s: no restart asked", what);                 check(g_reboots == 0, w);
    snprintf(w, sizeof(w), "%s: the timer is armed again for the retry", what);
    check(nvs_sim_timer_armed() && nvs_sim_timer_delay_us() == RETRY_US, w);
    snprintf(w, sizeof(w), "%s: the board still runs the trial (its announcement says trial, or refused while the record still holds a latch)", what);
    unsigned st = (bus_binding_announce_word() >> 12) & 0xF;
    check(bus_binding_active_is_trial() && (st == 2 || st == 4), w);
}
static void case_revert_writes_only_what_changes() {
    printf("-- a revert writes only the keys that change, the state key last\n");
    setup_trial(false);
    timer_fire();
    check(said_n("REVERTED from beta") == 1 && g_reboots == 1, "answered reverted once, one restart");
    check(sets_logged() == "state name mqtt store docs reverts tfp why state ",
          "the state key says reverting first, then the four keys of the binding, the bookkeeping (deny did not change), the state key last");
    NextBoot b = next_boot();
    check(b.src == 2 && !b.trial && is_a(b) && !b.timer, "next boot: back on alpha, confirmed, no timer");
    setup_trial(true);
    timer_fire();
    check(sets_logged() == "state name mqtt store docs reverts tfp why state ", "with history: the same keys (the counters of another target change, deny is the same)");
}
static void case_revert_store_fails(bool history) {
    printf("-- a revert whose store fails (history=%d): every write failing, or the power cut, at every step\n", (int)history);
    setup_trial(history);
    uint32_t reverts_before = 99;
    nvs_sim_get_num(TIER_NS, "bus.d.reverts", &reverts_before);
    timer_fire();
    int total = (int)nvs_sim_log_size();
    check(total == 9, "setup: the number of writes of a clean revert");
    for (int mode = 0; mode < 2; mode++) {
        for (int n = 0; n < total; n++) {
            setup_trial(history);
            if (mode == 0) nvs_sim_fail_after_sets(n); else nvs_sim_cut_after_sets(n);
            timer_fire();
            char what[100];
            snprintf(what, sizeof(what), "%s at write %d", mode ? "cut" : "failing", n + 1);
            expect_revert_not_stored(what);
            uint32_t rv = 99;
            if (n <= 5) check(nvs_sim_get_num(TIER_NS, "bus.d.reverts", &rv) && rv == reverts_before, "a stop before the counters are written leaves them as the trial boot read them (not counted yet)");
            // the first write says "reverting" (state 3).  Before it the trial is whole; from it on the record reads as alpha,
            // whatever the keys of the binding hold, so no next boot is a trial on a mix
            check(stored_state() == (n == 0 ? 2 : 3), "the stored state key is still trial before the first write, reverting after it");
            NextBoot b = next_boot();
            if (n == 0) {
                snprintf(what, sizeof(what), "%s at write 1: next boot a trial of beta again, with its window", mode ? "cut" : "failing");
                check(b.src == 2 && b.trial && is_b(b) && b.timer && b.delay == WINDOW_US, what);
            } else {
                snprintf(what, sizeof(what), "%s at write %d: next boot alpha whole, confirmed, no trial, no timer (a revert that has begun reads as the binding it goes back to)", mode ? "cut" : "failing", n + 1);
                check(b.src == 2 && !b.trial && is_a(b) && !b.timer, what);
            }
            // the running board, once the fault is gone, finishes the revert, and the tier is as after a revert that never failed
            if (mode == 0) {
                setup_trial(history);
                nvs_sim_fail_after_sets(n);
                timer_fire();
                nvs_sim_fail_after_sets(-1);
                clear_answers();
                timer_fire();
                check(said("REVERTED") && g_reboots == 1, "the retry: the revert is completed and the board restarts");
                b = next_boot();
                check(b.src == 2 && !b.trial && is_a(b), "and the board is back on alpha, confirmed");
            }
        }
    }
}
static void case_revert_commit_fails() {
    printf("-- a revert whose commit fails\n");
    for (int history = 0; history < 2; history++) {
        setup_trial(history != 0);
        nvs_sim_fail_commit(true);
        timer_fire();
        expect_revert_not_stored("commit fails");
        check(stored_state() == 1, "every write reached the store: the state key is confirmed");
        nvs_sim_fail_commit(false);
        NextBoot b = next_boot();
        check(b.src == 2 && !b.trial && is_a(b) && !b.timer, "next boot: alpha, confirmed (the tier is not left)");

        // the power cut at the commit: every write is in, the commit is not
        setup_trial(history != 0);
        nvs_sim_cut_at_commit();
        timer_fire();
        expect_revert_not_stored("power cut at the commit");
        check(stored_state() == 1, "every write reached the store: the state key is confirmed");
        b = next_boot();
        check(b.src == 2 && !b.trial && is_a(b) && !b.timer, "next boot: alpha, confirmed");
    }
}
static void case_revert_is_tried_again() {
    printf("-- a revert that could not be stored is tried again, and ends as a clean revert\n");
    for (int history = 0; history < 2; history++) {
        setup_trial(history != 0);
        timer_fire();
        std::string clean = nvs_sim_dump(TIER_NS);
        int total = (int)nvs_sim_log_size();
        for (int n = 0; n < total; n++) {
            setup_trial(history != 0);
            nvs_sim_fail_after_sets(n);
            timer_fire();
            int starts = nvs_sim_timer_starts();
            timer_fire();                       // the retry, still failing
            // (the Arduino setting starts the timer once more: the grace the tick gets before the timer's task takes the window)
            check(nvs_sim_timer_starts() == starts + (ARDUINO_SEAM ? 2 : 1) && nvs_sim_timer_armed(), "still failing: armed again");
            check(said_n("bus REFUSED: revert not stored (nvs)") == 1 && g_reboots == 0, "said once, still no restart");
            nvs_sim_fail_after_sets(-1);
            timer_fire();                       // the retry that works
            check(said_n("REVERTED from beta") == 1 && g_reboots == 1, "after the store works: answered reverted, one restart");
            check(nvs_sim_dump(TIER_NS) == clean,
                  "the tier ends exactly as after a revert that never failed (the count of reverts is not counted twice)");
        }
    }
}
static void case_revert_record_gone() {
    printf("-- a revert with no record: nothing to store, the board restarts as before\n");
    setup_trial(false);
    nvs_sim_erase_key(TIER_NS, "bus.d.state");
    timer_fire();
    check(g_reboots == 1 && !said("not stored"), "restarted, not answered as a store failure");
    // and a proof that arrives before the restart finds the trial over: no store, no answer
    setup_trial(false);
    nvs_sim_erase_key(TIER_NS, "bus.d.state");
    g_on_reboot = []() { echo(); };
    timer_fire();
    check(g_reboots == 1 && !said("not stored") && !said("confirmed"), "an echo before the restart does not try to confirm a trial that is over");
}

// --- a proof that arrives after the revert was stored, before the answer and the restart --------------------------------------
// The revert is stored, the flag is free, the answer is published and the restart is asked (it waits 50 ms on a board).  An
// echo or a store note in that stretch must not confirm the trial: the answer was "reverted", and the next boot is the binding
// before.  (The generated orders below put such events into the gaps of every writer.)
static void case_a_proof_after_a_stored_revert() {
    printf("-- a proof that arrives after a stored revert, before the restart\n");
    // over a confirmed alpha, while the answer is published
    setup_trial(false);
    g_hooks.push_back([]() { echo(); });
    timer_fire();
    check(said_n("REVERTED from beta") == 1 && !said("confirmed") && g_reboots == 1, "the echo during the answer: reverted, not confirmed, one restart");
    NextBoot nb = next_boot();
    check(is_a(nb) && !nb.trial, "and the next boot is alpha, confirmed");
    // the same, with a history of three reverts behind it
    setup_trial(true);
    g_hooks.push_back([]() { echo(); });
    timer_fire();
    nb = next_boot();
    check(said_n("REVERTED from beta") == 1 && !said("confirmed") && is_a(nb) && !nb.trial, "the same with three reverts behind the tier");
    // first-ever trial: the revert makes the tier Empty; an echo during the restart delay
    fresh(0);
    command(NS_DEV, LINE_ALPHA);
    boot();
    bus_binding_note_store_vacuous("bus");
    clear_answers();
    g_on_reboot = []() { echo(); };
    timer_fire();
    nb = next_boot();
    check(said_n("REVERTED from alpha") == 1 && !said("confirmed") && nb.src == 1 && !nb.trial, "first-ever trial, echo during the restart: the next boot is the compiled address");
    // config:http (the store plane required): the echo held, the store's success note arrives during the restart
    fresh(0);
    confirm_alpha();
    command(NS_DEV, LINE_BETA);
    boot();                                  // no note_store_vacuous: the store plane is required
    echo();
    clear_answers();
    g_on_reboot = []() { bus_binding_note_store_ok(); };
    timer_fire();
    nb = next_boot();
    check(said_n("REVERTED from beta") == 1 && !said("confirmed") && is_a(nb) && !nb.trial, "config:http, the store's success note during the restart: reverted, not confirmed");
    // the answer says what is stored once, and a later echo of the retry is still ignored
    setup_trial(false);
    timer_fire();
    echo(); echo();
    nb = next_boot();
    check(said_n("confirmed") == 0 && is_a(nb) && !nb.trial, "an echo after the restart was asked (a second one too) confirms nothing");
}

// --- the confirm, the revert timer and a command share one flag ----------------------------------------------------
static void case_confirm_and_revert_wait_for_a_command() {
    printf("-- a confirm or a revert that arrives while a command is being handled waits\n");
    setup_trial(false);
    g_hooks.push_back([]() { echo(); });     // the echo arrives from the main loop while the command answers
    int sets = nvs_sim_stats().sets;
    command(NS_DEV, LINE_GAMMA);             // refused: a trial is in progress
    check(said("trial in progress"), "setup: the command was refused (a trial is in progress)");
    check(!said("confirmed") && nvs_sim_stats().sets == sets && nvs_sim_timer_armed(),
          "the echo found the flag taken: nothing written, not confirmed, the timer still armed");
    echo();
    check(said_n("confirmed") == 1, "the next echo confirms");

    setup_trial(false);
    g_hooks.push_back([]() { timer_task_fire(); });   // the window ends while the command answers (the timer's task)
    sets = nvs_sim_stats().sets;
    command(NS_DEV, LINE_GAMMA);
    check(!said("REVERTED") && g_reboots == 0 && nvs_sim_stats().sets == sets, "the timer found the flag taken: no revert, no restart");
    check(nvs_sim_timer_armed() && nvs_sim_timer_delay_us() == LOOK_AGAIN_US, "it looks again after a second");
    timer_fire();
    check(said_n("REVERTED from beta") == 1 && g_reboots == 1, "and then reverts");
}
static void case_a_late_revert_after_a_confirm_does_nothing() {
    printf("-- a revert timer that fires after the confirm (its call was already on the way) does nothing\n");
    setup_trial(false);
    echo();
    check(said_n("confirmed") == 1, "setup: confirmed");
    int sets = nvs_sim_stats().sets;
    nvs_sim_timer_force_arm();
    timer_fire();
    check(!said("REVERTED") && g_reboots == 0 && nvs_sim_stats().sets == sets, "no revert, no restart, nothing written");
}

// --- a confirm that cannot be stored must not say "confirmed": its store fails at the first write, or past its last -----
static void case_confirm_fails_at_the_first_write_or_past_the_last() {
    printf("-- a trial stored, the confirm's store fails after 0 writes, and after 13 (which a confirm never gets to)\n");
    for (int fail_after = 0; fail_after <= 13; fail_after += 13) {
        fresh(0);
        command(NS_DEV, "bus=alpha mqtt=mqtt://192.0.2.20:1883 store=http://192.0.2.20:8420");
        boot();
        nvs_sim_fail_after_sets(fail_after);
        bus_binding_note_store_vacuous("bus");
        clear_answers();
        echo();
        nvs_sim_fail_after_sets(-1);
        NextBoot b = next_boot();
        if (fail_after == 0) {
            check(!said("confirmed") && said("confirm not stored"), "fails at the first write: not answered confirmed");
            check(b.src == 2 && b.trial && b.mqtt == A_MQTT && nvs_sim_has(TIER_NS, "bus.d.state"),
                  "next boot: still on alpha, per-device tier, a trial again (the base code left the tier, source 1)");
        } else {
            check(said("confirmed"), "the thirteenth write is never reached (only the state key changes): confirmed");
            check(b.src == 2 && !b.trial && b.mqtt == A_MQTT, "next boot: alpha, confirmed");
        }
    }
}

// --- the unknown-key mark on the new answers ----------------------------------------------------------------------
static void case_marks() {
    printf("-- the unknown-key mark on the new answers\n");
    fresh(20096);   // no room at all
    command(NS_DEV, "bus=alpha mqtt=mqtt://192.0.2.20:1883 foo=1");
    check(g_status[g_nstatus - 1] == "_device/test-board-1/status = bus REFUSED: not stored (nvs) (UNKNOWN KEY IGNORED)",
          "a trial that could not be stored, with an unknown key: the answer carries the mark");
    fresh(0);
    confirm_alpha();
    nvs_sim_fail_after_sets(0);
    command(NS_ALL, "bus=beta store=http://192.0.2.31:8420 foo=1");
    check(last_answer() == "_device/test-board-1/status = bus REFUSED: not stored (nvs) (UNKNOWN KEY IGNORED)",
          "a cached binding that could not be stored, with an unknown key: the same");
    nvs_sim_fail_after_sets(-1);
    clear_answers();
    command(NS_ALL, "bus=beta store=http://192.0.2.31:8420");
    check(said("cached") && !said("UNKNOWN"), "no unknown key: no mark");
    clear_answers();
    nvs_sim_fail_after_sets(0);
    command(NS_ALL, "bus=beta store=http://192.0.2.32:8420");
    check(last_answer() == "_device/test-board-1/status = bus REFUSED: not stored (nvs)", "not stored, no unknown key: no mark");
    // busy is answered before the text is parsed: it cannot know
    fresh(0);
    g_hooks.push_back([]() { command(NS_DEV, "bus=beta mqtt=mqtt://192.0.2.30:1883 foo=1"); });
    command(NS_DEV, LINE_ALPHA);
    check(said_n("bus REFUSED: busy") == 1 && last_answer() == "_device/test-board-1/status = bus REFUSED: busy",
          "busy: no mark, the text is not read before the flag is taken");
}

__attribute__((noinline)) static size_t deepest_frame() {
    nvs_sim_depth_mark(__builtin_frame_address(0));
    command(NS_DEV, LINE_BETA);
    return nvs_sim_depth();
}
// A build with address or undefined-behaviour checks (-fsanitize=...) puts its own variables into every frame.
#if defined(__SANITIZE_ADDRESS__) || defined(__SANITIZE_UNDEFINED__)
#define NVS_HOST_CHECKS_ON 1
#elif defined(__has_feature)
#if __has_feature(address_sanitizer) || __has_feature(undefined_behavior_sanitizer)
#define NVS_HOST_CHECKS_ON 1
#endif
#endif
static void case_stack_depth() {
    printf("-- how deep the command goes on the stack, to its deepest store call\n");
#ifdef NVS_HOST_CHECKS_ON
    // the checks put their own variables into every frame (4704 bytes against the limit of 1536 here): the figure means nothing
    printf("   SKIPPED: this build has address or undefined-behaviour checks; the stack figure is only for the size the firmware is built at\n");
    return;
#endif
    fresh(0);
    confirm_alpha();
    size_t d = deepest_frame();
    printf("   deepest store call %zu bytes below the caller (limit %d)\n", d, 1536);
    check(d > 0, "the probe saw the store calls");
    check(d <= 1536, "the command's frames to its deepest store call fit the limit");
}

// ---------------------------------------------------------------------------------------------------------------------
// A confirm that comes after a revert that stopped half way (the board still runs the trial): it is computed from the
// binding the board runs on, never from what the store holds.  A revert call that comes after both planes held does nothing.
// ---------------------------------------------------------------------------------------------------------------------
static std::string tkey(char t, const char* f);
static std::string tstr(char t, const char* f);
static void case_confirm_after_a_half_revert() {
    printf("-- a revert stops at each write, the store works again, both planes hold: the confirm is beta whole\n");
    for (int history = 0; history < 2; history++) {
        for (int k = 0; k <= 9; k++) {                       // k = 9: the commit fails (every write reached the store)
            setup_trial(history != 0);
            if (k < 9) nvs_sim_fail_after_sets(k); else nvs_sim_fail_commit(true);
            timer_fire();
            nvs_sim_fail_after_sets(-1);
            nvs_sim_fail_commit(false);
            clear_answers();
            echo();
            char w[120];
            snprintf(w, sizeof(w), "revert stopped at %d (history %d): answered confirmed once", k, history);
            check(said_n("confirmed") == 1 && said("bus=beta confirmed"), w);
            NextBoot b = next_boot();
            snprintf(w, sizeof(w), "revert stopped at %d (history %d): next boot is beta whole, confirmed, no trial", k, history);
            check(b.src == 2 && !b.trial && is_b(b) && !b.timer && tstr('d', "docs") == B_STORE, w);
            uint32_t v = 99;
            snprintf(w, sizeof(w), "revert stopped at %d (history %d): the counters are those of a confirm", k, history);
            check(nvs_sim_get_num(TIER_NS, "bus.d.reverts", &v) && v == 0 && nvs_sim_get_num(TIER_NS, "bus.d.deny", &v) && v == 0, w);
        }
    }
}
static void case_confirm_that_fails_after_a_half_revert() {
    printf("-- ... and the confirm itself fails at each of its writes: the next boot is beta whole or alpha whole, never a mix\n");
    for (int k = 0; k <= 9; k++) {
        for (int mode = 0; mode < 2; mode++) {
            for (int j = 0; j < 12; j++) {
                setup_trial(true);
                if (k < 9) nvs_sim_fail_after_sets(k); else nvs_sim_fail_commit(true);
                timer_fire();
                nvs_sim_fail_after_sets(-1);
                nvs_sim_fail_commit(false);
                clear_answers();
                if (mode == 0) nvs_sim_fail_after_sets(j); else nvs_sim_cut_after_sets(j);
                echo();
                bool hit = nvs_sim_stats().failed_sets > 0;
                nvs_sim_fail_after_sets(-1);
                NextBoot b = next_boot();
                char w[140];
                snprintf(w, sizeof(w), "revert stopped at %d, confirm %s at write %d: not a mix", k, mode ? "cut" : "failing", j + 1);
                check(is_a(b) || is_b(b), w);
                snprintf(w, sizeof(w), "revert stopped at %d, confirm %s at write %d: confirmed answered only when stored", k, mode ? "cut" : "failing", j + 1);
                check(!said("confirmed") || (is_b(b) && !b.trial), w);
                if (!hit) break;
            }
        }
    }
}
static void case_no_revert_once_both_planes_held() {
    printf("-- both planes held and the confirm cannot be stored: a revert call (late, or looking again) does nothing\n");
    setup_trial(false);
    nvs_sim_fail_after_sets(0);
    echo();
    nvs_sim_fail_after_sets(-1);
    int starts = nvs_sim_timer_starts();
    clear_answers();
    nvs_sim_timer_force_arm();
    timer_fire();
    check(!said("REVERTED") && g_reboots == 0 && !said("revert not stored"), "a late call: no revert, no answer, no restart");
    check(nvs_sim_timer_starts() == starts && !nvs_sim_timer_armed(), "and the timer is not started again");
    // a call that finds the flag taken must not start the timer again after the confirm has stopped it
    setup_trial(false);
    nvs_sim_fail_after_sets(0);
    echo();
    nvs_sim_fail_after_sets(-1);
    starts = nvs_sim_timer_starts();
    g_hooks.push_back([]() { nvs_sim_timer_force_arm(); timer_task_fire(); });
    command(NS_DEV, LINE_GAMMA);                 // refused (a trial is open); the late call arrives while it answers
    check(!said("REVERTED") && g_reboots == 0 && nvs_sim_timer_starts() == starts && !nvs_sim_timer_armed(),
          "a call that finds the flag taken after the planes held: no revert, and no timer started again");
    echo();
    check(said_n("confirmed") == 1, "the next echo stores the confirm");
}

// ---------------------------------------------------------------------------------------------------------------------
// A command after a revert that stopped half way.  The board still runs the trial (it was not restarted), and the store may
// already read as the previous binding, confirmed.  The command is judged against the binding the board RUNS, as the confirm
// and the revert are: a second change is refused as during any trial, whatever the store holds.
// ---------------------------------------------------------------------------------------------------------------------
static void case_command_after_a_half_revert() {
    printf("-- a command after a revert that stopped half way is refused as during any trial\n");
    int reached_state3 = 0, runs = 0;
    for (int tier = 0; tier < 2; tier++) {
        const char* ns = tier ? NS_ALL : NS_DEV;
        const char* skey = tier ? "bus.g.state" : "bus.d.state";
        for (int history = 0; history < 3; history++) {   // 0: a trial over a confirmed alpha, 1: with three reverts behind it, 2: the tier's first-ever trial
            for (int k = 0; k < 24; k++) {
                if (history == 2) {
                    fresh(0);
                    command(ns, LINE_BETA);
                    boot();
                    bus_binding_note_store_vacuous("bus");
                    clear_answers();
                } else setup_trial(history, ns);
                nvs_sim_fail_one_set(k);
                int failed0 = nvs_sim_stats().failed_sets;
                timer_fire();
                nvs_sim_clear_faults();
                if (nvs_sim_stats().failed_sets == failed0) break;   // the revert had fewer writes than k
                uint32_t st = 9;
                nvs_sim_get_num(TIER_NS, skey, &st);
                if (st == 3) reached_state3++;
                static const char* lines[4] = {LINE_ALPHA, LINE_GAMMA, LINE_BETA, LINE_PARTIAL};
                for (int c = 0; c < 4; c++) {
                    clear_answers();
                    std::string before = nvs_sim_dump(TIER_NS);
                    command(ns, lines[c]);
                    runs++;
                    bool ok = said("trial in progress") && !said("unchanged") && !said("trial (seq") && g_reboots == 0 && nvs_sim_dump(TIER_NS) == before;
                    if (!ok) { printf("   tier %d history %d set %d command %d: said '%s', restarts %d\n", tier, history, k, c, last_answer().c_str(), g_reboots); }
                    check(ok, "the command is refused (a trial in progress), nothing is written, no restart");
                }
                NextBoot nb = next_boot();
                check(st != 3 ? true : history == 2 ? (nb.src == 1 && !nb.trial) : (is_a(nb) && !nb.trial), "and the next boot is the binding before the trial, whole (the compiled address after a first-ever trial)");
            }
        }
    }
    printf("   %d runs, in %d of them the store read as the previous binding (state 3)\n", runs, reached_state3);
    check(reached_state3 > 0, "the half-stored revert was reached");
}

// --- a command that gets in while a stored revert answers or restarts, and whose store the restart cuts -----------------------
// The revert is stored and the board is about to restart (50 ms on a board).  A command that is taken in that stretch starts
// to store, and the restart can land inside its store: a command cut before its last write leaves the tier reading as before (the
// binding before), one cut at its commit holds the command's whole trial, and the board, which said "reverted from beta", would then
// boot the command's trial, not the binding before.  The generated
// gap runs let a second event run to its end, so they could not see it; the restart cuts it here, after each of its writes and at
// its commit.  The flag covers the revert's answer and restart: the command is answered `busy`, writes nothing, and the next boot
// is the binding before.
static void case_a_command_cut_by_the_restart_of_a_revert() {
    printf("-- a command that gets in during a stored revert's answer or restart, cut by the restart\n");
    int runs = 0, reached = 0, wrote = 0;
    static const char* lines[2] = {LINE_GAMMA, LINE_PARTIAL};
    for (int ttier = 0; ttier < 2; ttier++) {          // the tier the trial runs on
        const char* tns = ttier ? NS_ALL : NS_DEV;
        for (int history = 0; history < 3; history++) {   // 0: over a confirmed alpha, 1: three reverts behind it, 2: first-ever trial
            for (int ctier = 0; ctier < 2; ctier++) {       // the tier the command is for
                const char* cns = ctier ? NS_ALL : NS_DEV;
                for (int partial = 0; partial < 2; partial++) {
                    for (int gap = 0; gap < 2; gap++) {       // 0: during the answer, 1: during the restart
                        for (int n = -1; n < 32; n++) {       // n writes before the cut; -1: the cut at the commit
                            if (history == 2) {
                                fresh(0);
                                command(tns, LINE_BETA);
                                boot();
                                bus_binding_note_store_vacuous("bus");
                                clear_answers();
                            } else setup_trial(history, tns);
                            std::string before;
                            int f0 = 0;
                            bool ran = false;
                            auto cmd = [&]() {
                                before = nvs_sim_dump(TIER_NS);
                                f0 = store_failures();
                                if (n >= 0) nvs_sim_cut_after_sets(n); else nvs_sim_cut_at_commit();
                                command(cns, lines[partial]);
                                ran = true;
                            };
                            if (gap == 0) g_hooks.push_back(cmd); else g_on_reboot = cmd;
                            timer_fire();
                            bool cut = store_failures() > f0;
                            std::string after = nvs_sim_dump(TIER_NS);
                            nvs_sim_clear_faults();
                            runs++;
                            if (cut) reached++;
                            if (after != before) wrote++;
                            bool ok = ran && said_n("REVERTED from beta") + said_n("REVERTED from alpha") == 1 && said("busy") && !said("trial (seq") &&
                                      g_reboots == 1 && after == before;
                            NextBoot nb = next_boot();
                            bool next_ok = history == 2 ? (nb.src == 1 && !nb.trial) : (is_a(nb) && !nb.trial);
                            if (!ok || !next_ok)
                                printf("   trial tier %d history %d command tier %d partial %d gap %d cut %d: said '%s', restarts %d, next boot %s%s\n",
                                       ttier, history, ctier, partial, gap, n, last_answer().c_str(), g_reboots, nb.name.c_str(), nb.trial ? " (trial)" : "");
                            check(ok, "the command is answered busy, writes nothing, and the revert's answer and restart stand");
                            check(next_ok, "and the next boot is the binding before the trial (the compiled address after a first-ever trial)");
                            if (!cut && n >= 0) break;   // the command wrote fewer than n keys: the cuts after the last write are the commit's
                        }
                    }
                }
            }
        }
    }
    printf("   %d runs, %d of them with a cut reached, %d with something written\n", runs, reached, wrote);
}

// --- the revert call and the flag, at each of its ends ---------------------------------------------------------------------------
// A revert whose record is gone restarts too, so it keeps the flag over the restart like a stored one; a call that finds no trial
// (the revert was stored already, and the call was on its way) restarts nothing and gives the flag back.
static void case_the_flag_at_each_end_of_a_revert_call() {
    printf("-- the revert call keeps the flag over a restart, and gives it back when none follows\n");
    // the record is gone: the board restarts, and a command in the restart is answered busy
    setup_trial(false);
    nvs_sim_erase_key(TIER_NS, "bus.d.state");
    std::string before = nvs_sim_dump(TIER_NS);
    g_on_reboot = []() { command(NS_DEV, LINE_GAMMA); };
    timer_fire();
    check(g_reboots == 1 && said("busy") && !said("trial (seq") && nvs_sim_dump(TIER_NS) == before, "a revert with no record: a command during its restart is answered busy and writes nothing");
    echo();
    echo();
    check(!said("confirm") && nvs_sim_dump(TIER_NS) == before, "and an echo after that restart was asked (a second one too) tries no confirm and says nothing: the trial is over");
    // a call with no trial left (the revert was stored, the board went on running here): nothing restarts, and the flag is free
    setup_trial(false);
    timer_fire();
    clear_answers();
    nvs_sim_timer_force_arm();
    timer_fire();
    check(g_reboots == 0 && !said("REVERTED"), "a late revert call after a stored revert restarts nothing and answers nothing");
    command(NS_DEV, LINE_GAMMA);
    check(!said("busy") && said("trial (seq"), "and gave the flag back: the next command is taken");
}

// --- a stated limit: a global command after a revert of a first-ever per-device trial that stopped half way --------------------
// The tier's first-ever trial was reverted and the revert stopped (a failed flash write other than its very first, or a failed
// commit), so the board runs the trial and the tier reads as Empty (the revert has begun: the previous binding is nothing).  A
// command for the OTHER (global) tier then counts as the active tier's: it arms a trial and restarts, where the specification
// says a command for a tier below the active one is only cached.  Why it is kept: "cached" would boot the global binding at the
// next start without a trial.  What the next boot is: one whole binding, never a mix.  It needs such a failure and a global
// command before any revert is stored: a failed retry (30 s) or a confirm that cannot be stored leaves the stretch open too.  A
// failure of the very first write gives no limit: the tier still reads Trial and the command is answered `cached`.
static void first_trial_then_a_stopped_revert(int k) {
    fresh(0);
    command(NS_DEV, LINE_ALPHA);
    boot();
    bus_binding_note_store_vacuous("bus");
    clear_answers();
    nvs_sim_fail_after_sets(k);
    timer_fire();
    nvs_sim_clear_faults();
    clear_answers();
}
static void case_a_stated_limit_global_command_after_a_stopped_first_revert() {
    printf("-- a stated limit: a global command after a first-ever per-device revert that stopped half way arms a trial\n");
    for (int k = 1; k <= 2; k++) {
        first_trial_then_a_stopped_revert(k);
        command(NS_ALL, LINE_DELTA);
        check(said("trial (seq") && !said("cached") && g_reboots == 1, "the global command is taken as the active tier's: a trial, and a restart");
        NextBoot nb = next_boot();
        check(nb.src == 3 && nb.trial && nb.name == "delta" && nb.mqtt == "mqtt://192.0.2.50:1883" && nb.store == "http://192.0.2.50:8420",
              "the next boot is that global trial, whole");
        uint32_t reverts = 0;
        nvs_sim_get_num(TIER_NS, "bus.d.reverts", &reverts);
        check(k == 1 ? reverts == 0 : reverts <= 1, "the stopped revert is not counted at all when it stopped before the counters, and once at most after");
    }
    // a partial command there merges onto the compiled address
    first_trial_then_a_stopped_revert(1);
    command(NS_ALL, "bus=delta store=http://192.0.2.99:8420");
    NextBoot nb = next_boot();
    check(said("trial (seq") && nb.src == 3 && nb.trial && nb.mqtt == "mqtt://192.0.2.10:1883" && nb.store == "http://192.0.2.99:8420",
          "a partial command merges onto the compiled address");
    // the global command's own store fails: the global tier is dropped and the next boot is the compiled address
    int stopped_ok = 0;
    for (int k = 0; k < 16; k++) {
        first_trial_then_a_stopped_revert(1);
        nvs_sim_fail_after_sets(k);
        command(NS_ALL, LINE_DELTA);
        nvs_sim_clear_faults();
        bool not_stored = said("not stored");
        nb = next_boot();
        if (not_stored) stopped_ok++;
        check(not_stored ? (nb.src == 1 && !nb.trial) : (nb.src == 3 && nb.trial && nb.name == "delta"),
              "the global store failing: the compiled address; stored: the global trial whole");
    }
    check(stopped_ok > 0, "the failed global store was reached");
    // over a confirmed global binding the same failure leaves it whole (it used to drop it: the old cost of a failed change)
    fresh(0);
    command(NS_ALL, LINE_GAMMA);
    boot();
    bus_binding_note_store_vacuous("bus");
    echo();
    command(NS_DEV, LINE_ALPHA);
    boot();
    bus_binding_note_store_vacuous("bus");
    nvs_sim_fail_after_sets(1);
    timer_fire();
    nvs_sim_clear_faults();
    clear_answers();
    nvs_sim_fail_after_sets(2);
    command(NS_ALL, LINE_DELTA);
    nvs_sim_clear_faults();
    nb = next_boot();
    check(said("not stored") && nb.src == 3 && !nb.trial && nb.name == "gamma", "over a confirmed global binding, a failed global store leaves that binding whole");
    // the control: while the trial is whole, the same command is only cached, with no restart
    fresh(0);
    command(NS_DEV, LINE_ALPHA);
    boot();
    bus_binding_note_store_vacuous("bus");
    clear_answers();
    command(NS_ALL, LINE_DELTA);
    check(said("cached") && g_reboots == 0, "control: with the trial whole, a global command is cached and nothing restarts");
}

// ---------------------------------------------------------------------------------------------------------------------
// A first-ever trial on an empty tier that is reverted: the tier goes back to Empty, never to a Confirmed record with
// empty addresses.  The counters stay, so the three-revert latch holds.
// ---------------------------------------------------------------------------------------------------------------------
static void first_trial(char tier, const char* line) {
    fresh(0);
    command(tier == 'd' ? NS_DEV : NS_ALL, line);
    boot();
    bus_binding_note_store_vacuous("bus");
    clear_answers();
    nvs_sim_log_clear();
}
static void write_empty_confirmed_record(char tier) {   // what an older version left behind after such a revert
    nvs_handle_t h;
    nvs_open("composeio", NVS_READWRITE, &h);
    const char* fields[] = {"name", "mqtt", "store", "docs", "pname", "pmqtt", "pstore", "pdocs"};
    for (const char* f : fields) { std::string k = tkey(tier, f); nvs_set_str(h, k.c_str(), ""); }
    nvs_set_u8(h, tkey(tier, "state").c_str(), 1);
    nvs_commit(h);
    nvs_close(h);
}
static void case_first_trial_reverted() {
    printf("-- a first-ever trial that is reverted leaves the tier Empty (per-device and global; whole and partial commands)\n");
    struct Row { char tier; const char* line; const char* what; };
    Row rows[] = {{'d', LINE_ALPHA, "per-device, whole"}, {'g', LINE_ALPHA, "global, whole"},
                  {'d', "bus=gamma store=http://192.0.2.99:8420", "per-device, store= alone"},
                  {'g', "bus=gamma store=http://192.0.2.99:8420", "global, store= alone"}};
    for (auto& r : rows) {
        char w[160];
        first_trial(r.tier, r.line);
        unsigned want_src = r.tier == 'd' ? 2 : 3;
        check(bus_binding_active_source() == want_src && bus_binding_active_is_trial(), "setup: the trial runs");
        timer_fire();
        snprintf(w, sizeof(w), "%s: answered reverted once, one restart", r.what);
        check(said_n("REVERTED from") == 1 && g_reboots == 1, w);
        snprintf(w, sizeof(w), "%s: writes: reverting, the counters, then Empty; the binding keys are left alone", r.what);
        check(sets_logged() == "state reverts tfp why state ", w);
        snprintf(w, sizeof(w), "%s: the state key is Empty (0), not Confirmed", r.what);
        uint32_t v = 99;
        check(nvs_sim_get_num(TIER_NS, tkey(r.tier, "state").c_str(), &v) && v == 0, w);
        NextBoot b = next_boot();
        snprintf(w, sizeof(w), "%s: next boot on the compiled address, not a trial, no timer", r.what);
        check(b.src == 1 && !b.trial && b.mqtt == "mqtt://192.0.2.10:1883" && b.store == "http://192.0.2.10:8420" && !b.timer, w);
        snprintf(w, sizeof(w), "%s: the counters stay (one revert counted)", r.what);
        check(nvs_sim_get_num(TIER_NS, tkey(r.tier, "reverts").c_str(), &v) && v == 1, w);
        // a second try of the same address is a trial again; three reverts latch it
        for (int i = 2; i <= 3; i++) {
            clear_answers();
            command(r.tier == 'd' ? NS_DEV : NS_ALL, r.line);
            snprintf(w, sizeof(w), "%s: try %d is taken as a trial", r.what, i);
            check(said("trial (seq") && g_reboots == 1, w);
            boot();
            bus_binding_note_store_vacuous("bus");
            timer_fire();
            boot();
        }
        clear_answers();
        command(r.tier == 'd' ? NS_DEV : NS_ALL, r.line);
        snprintf(w, sizeof(w), "%s: after three reverts the same address is refused (the latch held on an Empty tier)", r.what);
        check(said("REFUSED (3 reverts") && g_reboots == 0, w);
    }
}
static void case_first_trial_revert_fails() {
    printf("-- a revert of a first-ever trial that stops at any write: a trial or the Empty tier, never empty addresses\n");
    for (int tier = 0; tier < 2; tier++) {
        for (int mode = 0; mode < 2; mode++) {
            for (int n = 0; n < 8; n++) {
                char t = tier ? 'g' : 'd';
                first_trial(t, LINE_ALPHA);
                if (mode == 0) nvs_sim_fail_after_sets(n); else nvs_sim_cut_after_sets(n);
                timer_fire();
                bool hit = nvs_sim_stats().failed_sets > 0;
                nvs_sim_fail_after_sets(-1);
                char w[140];
                snprintf(w, sizeof(w), "tier %c %s at write %d: no restart and not answered reverted unless stored", t, mode ? "cut" : "failing", n + 1);
                check(hit ? (g_reboots == 0 && !said("REVERTED")) : (g_reboots == 1), w);
                NextBoot b = next_boot();
                snprintf(w, sizeof(w), "tier %c %s at write %d: the next boot is alpha's trial whole, or the compiled address (Empty tier); never an empty address", t, mode ? "cut" : "failing", n + 1);
                check(!b.mqtt.empty() && !b.store.empty() && ((b.trial && is_a(b)) || (!b.trial && b.src == 1)), w);
            }
        }
    }
}
static void case_empty_record_from_an_older_version() {
    printf("-- a Confirmed record with empty addresses (what an older version left) is read as Empty\n");
    for (int tier = 0; tier < 2; tier++) {
        char t = tier ? 'g' : 'd';
        fresh(0);
        write_empty_confirmed_record(t);
        NextBoot b = next_boot();
        check(b.src == 1 && !b.trial && b.mqtt == "mqtt://192.0.2.10:1883" && b.store == "http://192.0.2.10:8420",
              "the next boot is on the compiled address, not on empty addresses");
        check(bus_binding_active_name() == std::string("compiled"), "named compiled");
        clear_answers();
        command(t == 'd' ? NS_DEV : NS_ALL, "bus=gamma store=http://192.0.2.99:8420");   // a partial command merges onto the compiled floor
        check(said("trial (seq") && g_reboots == 1, "a command on such a tier is a first trial");
        b = next_boot();
        check(b.trial && b.mqtt == "mqtt://192.0.2.10:1883" && b.store == "http://192.0.2.99:8420", "its trial has the compiled broker and the new store address");
    }
}

// ---------------------------------------------------------------------------------------------------------------------
// Every order of the events that can meet a trial, up to four events, from several starts, each with the store working,
// failing at each write, failing at the commit, and cut at each write and at the commit.  A fault is on during ONE event
// of the order; the events after it find the store working again (a cut is a power loss: the board starts again from what
// was stored).  After each order the rules below are checked on the LAST event of it (every shorter order is also run, so
// every event is the last one of some order), with a real next boot.
//
//   S  a command on the per-device tier (a whole binding, gamma)     O  a command on the global tier (delta)
//   P  a partial command on the per-device tier (`bus= store=`)      W  the window ends: the revert timer's call
//   L  a revert call that was already on its way (the timer is armed by hand, as a late call from the timer task)
//   C  the broker's echo: both planes have held (a second C is the retry of a confirm)    N  note_reason
//   E  the echo alone    K  the store plane's success alone (events of the gap runs only; under config:http the confirm needs both)
//
// Rules:
//  1  an answer "confirmed X": the next boot is X whole, not a trial
//  2  an answer "REVERTED from X": the next boot is what the board ran on before X's trial was armed (as the store held it)
//  3  an answer "confirmed" or "REVERTED" after a store that failed during that event: never
//  4  a next boot is one whole binding, never a mix of two, and never an empty address (a trial too)
//  5  the board restarts only for a stored trial, a stored revert (the tier Empty when it had nothing before), or a record that is gone
//  6  after both planes held in this boot, a revert call does nothing: no answer, no restart, whatever the store did
//  7  once "REVERTED from X" was said, no later answer says "X confirmed" for the same trial (a new trial of X in between
//     is a new trial), and the next boot is what the LAST answer said (a confirmed X: X whole; a revert: the binding before;
//     a trial of Y: Y as a trial)
//
// The orders above put no event between the answer and the restart.  The gap runs further down do: the last event of an
// order is a writer (S, O, P: a command; C: the confirm; W, L: the revert) and a second event gets in during ITS ANSWER (the
// publish callback) or during ITS RESTART (the reboot callback):
//   e  the broker's echo      k  the store plane's success note      v  the store plane noted vacuous
//   g  a command on the per-device tier for another binding (gamma)  a  the same, for the binding the board runs
//   o  a command on the global tier for another binding (delta)      b  the same, for the binding the board runs
//   w  the window ends (the timer's call)    l  a revert call already on its way    n  a reason noted
// and, for the revert as writer only (W, L), four events whose STORE IS CUT by the restart that follows: a command with the
// restart landing after each of its writes (and at its commit), the case a second event that runs to its end cannot show:
//   c  a whole command on the per-device tier   d  a whole command on the global tier   (gamma, delta)
//   p  a partial command on the per-device tier  q  a partial command on the global tier
// A command that is taken there starts to store, and the restart of the revert cuts it: the cut leaves the tier as it was, or, at the
// commit, the command's whole trial, and the board, which said "reverted", boots that trial.  The flag that covers every writer is therefore kept over the
// revert's answer and restart, and the command is answered `busy`.
// ---------------------------------------------------------------------------------------------------------------------
static const char* COMPILED_TUPLE = "compiled|mqtt://192.0.2.10:1883|http://192.0.2.10:8420|http://192.0.2.10:8420";

struct TSnap { int state = -1; std::string name, mqtt, store, docs, pname, pmqtt, pstore, pdocs; };
static std::string tkey(char t, const char* f) { return std::string("bus.") + t + "." + f; }
static std::string tstr(char t, const char* f) { std::string v; nvs_sim_get_str(TIER_NS, tkey(t, f).c_str(), &v); return v; }
static TSnap read_tier(char t) {
    TSnap s;
    uint32_t v;
    s.state = nvs_sim_get_num(TIER_NS, tkey(t, "state").c_str(), &v) ? (int)v : -1;
    s.name = tstr(t, "name"); s.mqtt = tstr(t, "mqtt"); s.store = tstr(t, "store"); s.docs = tstr(t, "docs");
    s.pname = tstr(t, "pname"); s.pmqtt = tstr(t, "pmqtt"); s.pstore = tstr(t, "pstore"); s.pdocs = tstr(t, "pdocs");
    return s;
}
static std::string tup(const std::string& n, const std::string& m, const std::string& s, const std::string& d) { return n + "|" + m + "|" + s + "|" + d; }
static std::string tup_of(const TSnap& s) { return tup(s.name, s.mqtt, s.store, s.docs); }
// what the board's next boot would resolve to, read from the store with the precedence rules written out again here:
// "<source>:<tuple>" (the state key absent or Empty is no record; a Confirmed record with empty addresses is no record)
// One tier as the next boot reads it: false when the tier holds no record.  state 3 (a revert has begun) reads as the
// previous binding, and a Confirmed record with empty addresses (an older version's first-ever revert) as no record.
static bool tier_record(char t, std::string* tuple, int* state) {
    TSnap s = read_tier(t);
    if (s.state == 3) { s.name = s.pname; s.mqtt = s.pmqtt; s.store = s.pstore; s.docs = s.pdocs; s.state = 1; }
    bool empty = s.name.empty() && s.mqtt.empty() && s.store.empty();
    if (s.state <= 0 || (s.state == 1 && empty)) return false;
    *tuple = tup_of(s); *state = s.state;
    return true;
}
static std::string store_view() {
    static const char tiers[2] = {'d', 'g'};
    for (int i = 0; i < 2; i++) {
        std::string tu; int st;
        if (tier_record(tiers[i], &tu, &st)) return std::to_string(i + 2) + ":" + tu;
    }
    return std::string("1:") + COMPILED_TUPLE;
}
// the same, as the code itself resolved it after a real boot
static std::string boot_view() {
    unsigned src = bus_binding_active_source();
    // the docs plane has no accessor (nothing reads it); it is read from the store, as the next boot reads it
    TSnap ts = read_tier(src == 3 ? 'g' : 'd');
    std::string d = src == 1 ? std::string("http://192.0.2.10:8420") : ts.state == 3 ? ts.pdocs : ts.docs;
    return std::to_string(src) + ":" + tup(bus_binding_active_name(), bus_binding_active_mqtt(), bus_binding_active_store(), d);
}

// ===== A command that stops half way keeps the old binding  [CXC-REPOINT-COMMAND-KEEPS-OLD-BINDING] ===========================
// Starts: no record; Empty with the keys of an old binding and counters behind it; confirmed without and with a previous
// binding; confirmed with three reverts to gamma behind it (the latch); a revert that stopped at its k-th write, over a
// confirmed alpha, with and without the latch, and of a first-ever trial.  Branches: 0 per-device tier (armed), 1 global tier
// while the per-device tier is Empty (armed), 2 global tier while the per-device tier holds a binding (cached).  Commands:
// whole and partial.  Faults: every write failing, or the power cut, in turn; the commit failing; the power cut at the commit.
// After each: the next start (read by the code itself) is what it was before, the tier reads as before, the latch is the same,
// `seq` never went back; then the same command again, cut at each write; then once more with no fault: it arms a trial of the
// new binding (or caches it), and a trial that fails goes back to the old binding.
// ---------------------------------------------------------------------------------------------------------------------------
static std::map<std::string, std::pair<int, int>> g_k;   // check text -> (runs, failed)
static std::string g_kctx;
static std::vector<std::string> g_k_lines;   // the first failures (printed after the run: the stand-in logs are silenced during it)
static int g_k_printed = 0, g_k_runs = 0;
static void kcheck(bool ok, const char* what) {
    auto& e = g_k[what];
    e.first++;
    if (!ok) { e.second++; if (g_k_printed++ < 12) g_k_lines.push_back(std::string("  KEEP FAIL: ") + what + " | " + g_kctx); }
}
static NextBoot now_boot() {   // what the board runs now, without a restart
    NextBoot b;
    b.src = bus_binding_active_source(); b.trial = bus_binding_active_is_trial();
    b.mqtt = bus_binding_active_mqtt(); b.store = bus_binding_active_store(); b.name = bus_binding_active_name();
    b.timer = nvs_sim_timer_armed(); b.delay = nvs_sim_timer_delay_us();
    return b;
}
static std::string k_view(const NextBoot& b) {
    return std::to_string(b.src) + (b.trial ? "T|" : "C|") + b.name + "|" + b.mqtt + "|" + b.store + (b.timer ? "|timer" : "|-");
}
// what the tier reads as after a command that stopped over it: the same, except that a stored Trial (one the board does not run: the
// other tier won at the boot) reads as the binding before that trial, confirmed, because a tier cannot be read as a trial and as a
// previous binding at once, and the previous-binding keys must hold a confirmed binding
static std::string tier_str_after_a_stop(char t) {
    TSnap s = read_tier(t);
    if (s.state == 2 || s.state == 3) { s.name = s.pname; s.mqtt = s.pmqtt; s.store = s.pstore; s.docs = s.pdocs; s.state = 1; }
    bool empty = s.name.empty() && s.mqtt.empty() && s.store.empty();
    if (s.state <= 0 || empty) return "-";
    return tup_of(s) + "/" + std::to_string(s.state);
}
static std::string tier_str(char t) {
    std::string tu; int st;
    return tier_record(t, &tu, &st) ? tu + "/" + std::to_string(st) : std::string("-");
}
static std::string latch_of(char t) {   // reverts/deny/tfp/why as the code reads them (a key that is not there reads as zero)
    std::string s;
    static const char* f[3] = {"reverts", "deny", "tfp"};
    for (int i = 0; i < 3; i++) { uint32_t v; v = 0; nvs_sim_get_num(TIER_NS, tkey(t, f[i]).c_str(), &v); s += std::to_string(v) + "/"; }
    return s + tstr(t, "why");
}
static uint32_t seq_of(char t) { uint32_t v = 0; nvs_sim_get_num(TIER_NS, tkey(t, "seq").c_str(), &v); return v; }
struct KSnap { std::string view, tier, latch; uint32_t seq = 0; };
static KSnap ksnap(char t, bool norm = false) {
    KSnap s;
    s.view = k_view(next_boot());
    s.tier = norm ? tier_str_after_a_stop(t) : tier_str(t); s.latch = latch_of(t); s.seq = seq_of(t);
    return s;
}
static const char* K_LINES[2] = {LINE_BETA, LINE_PARTIAL};
// 0: built; 1: this start is not a start of a command (the stored trial is open: the command is refused); 2: no such start
static int keep_build(int branch, int kind, int k) {
    const char* ns = branch == 0 ? NS_DEV : NS_ALL;
    char t = branch == 0 ? 'd' : 'g';
    if (kind == 0) fresh(0);
    else if (kind == 1) { first_trial(t, LINE_ALPHA); timer_fire(); boot(); }
    else if (kind == 2) { fresh(0); confirm_alpha(ns); }
    else if (kind == 3) { fresh(0); confirm_alpha(ns); command(ns, LINE_GAMMA); boot(); bus_binding_note_store_vacuous("bus"); echo(); }
    else if (kind == 8) {   // the global tier holds a Trial (of beta, over a confirmed alpha) that the board does not run: the per-device tier won
        if (branch != 2) return 2;
        fresh(0); confirm_alpha(NS_ALL); command(NS_ALL, LINE_BETA); boot(); bus_binding_note_store_vacuous("bus");
        command(NS_DEV, LINE_DELTA); boot(); bus_binding_note_store_vacuous("bus"); echo();
    }
    else if (kind == 4) {
        fresh(0); confirm_alpha(ns);
        for (int i = 0; i < 3; i++) { command(ns, LINE_GAMMA); boot(); timer_fire(); boot(); }
    } else {
        if (kind == 7) { fresh(0); command(ns, LINE_BETA); boot(); bus_binding_note_store_vacuous("bus"); clear_answers(); }
        else setup_trial(kind == 6, ns);
        nvs_sim_fail_one_set(k);
        int f0 = nvs_sim_stats().failed_sets;
        timer_fire();
        nvs_sim_clear_faults();
        if (nvs_sim_stats().failed_sets == f0) return 2;   // the revert had fewer writes than k
        boot();
        uint32_t st = 0;
        nvs_sim_get_num(TIER_NS, tkey(t, "state").c_str(), &st);
        if (st == 2) return 1;
    }
    if (branch == 2 && kind != 8) { command(NS_DEV, LINE_DELTA); boot(); bus_binding_note_store_vacuous("bus"); echo(); }
    clear_answers();
    return 0;
}
static int said_seq() {
    std::string a = last_answer();
    size_t p = a.find("(seq ");
    return p == std::string::npos ? -1 : atoi(a.c_str() + p + 5);
}
static void keep_cell(int branch, int kind, int k) {
    const char* ns = branch == 0 ? NS_DEV : NS_ALL;
    char t = branch == 0 ? 'd' : 'g';
    bool armed = branch != 2;
    for (int cmd = 0; cmd < 2; cmd++) {
        const char* line = K_LINES[cmd];
        g_kctx = "branch " + std::to_string(branch) + " start " + std::to_string(kind) + "." + std::to_string(k) + " command " + (cmd ? "partial" : "whole");
        // the command with no fault: what it stores, and the binding before it
        if (keep_build(branch, kind, k) != 0) return;
        KSnap s0 = ksnap(t, kind == 8);
        clear_answers();
        command(ns, line);
        bool did = said("trial (seq") || said("cached");
        kcheck(did, "setup: the command is taken (a trial, or cached)");
        if (!did) continue;
        std::string newt = tier_str(t);
        auto after_stop = [&](const KSnap& s, const char* tag) {
            g_k_runs++;
            kcheck(g_reboots == 0 || tag[0] == 'r', "a stopped command asks for no restart");
            KSnap a = ksnap(t, kind == 8);
            kcheck(a.view == s.view, "the next start is what it was before the command");
            kcheck(a.tier == s.tier, "the tier reads as the binding it held before the command (a Trial the board does not run: as the binding before that trial)");
            kcheck(a.latch == s.latch, "the latch (reverts, deny, tfp, why) is as before");
            kcheck(a.seq >= s.seq, "seq has not gone back");
        };
        for (int fk = 1; fk <= 3; fk++) {   // 1: a write fails and so does every one after it; 2: a power cut; 3: a write fails ONCE, the next ones work
            for (int n = 0; n < 40; n++) {
                g_kctx = "branch " + std::to_string(branch) + " start " + std::to_string(kind) + "." + std::to_string(k) + " command " + (cmd ? "partial" : "whole") + (fk == 1 ? " fail@" : fk == 2 ? " cut@" : " fail-once@") + std::to_string(n);
                keep_build(branch, kind, k);
                KSnap s = ksnap(t, kind == 8);
                uint32_t sv0 = 0; bool had_state = nvs_sim_get_num(TIER_NS, tkey(t, "state").c_str(), &sv0);   // a tier with no `state` key has no record: no seq is carried
                clear_answers();
                int f0 = store_failures();
                if (fk == 1) nvs_sim_fail_after_sets(n); else if (fk == 2) nvs_sim_cut_after_sets(n); else nvs_sim_fail_one_set(n);
                command(ns, line);
                nvs_sim_clear_faults();
                if (store_failures() == f0) { kcheck(n > 0, "setup: the command has more than one write"); break; }
                kcheck(said("not stored"), "a stopped command answers: not stored");
                kcheck(!said("trial (seq") && !said("cached"), "a stopped command does not say trial or cached");
                after_stop(s, "s");
                uint32_t seq_stop = seq_of(t);
                if (kind == 4 && armed) {
                    clear_answers();
                    command(ns, LINE_GAMMA);
                    kcheck(said("REFUSED (3 reverts") && g_reboots == 0, "a command for the denied target is still refused");
                }
                // the same command again, cut at each write
                for (int m = 0; m < 40; m++) {
                    keep_build(branch, kind, k);
                    nvs_sim_cut_after_sets(n);
                    command(ns, line);
                    nvs_sim_clear_faults();
                    boot();
                    clear_answers();
                    int f1 = store_failures();
                    nvs_sim_cut_after_sets(m);
                    command(ns, line);
                    nvs_sim_clear_faults();
                    g_kctx += " again cut@" + std::to_string(m);
                    if (store_failures() == f1) break;
                    after_stop(s, "s");
                    g_kctx.resize(g_kctx.rfind(" again"));
                }
                // and once more, with no fault: the command is taken whole, and a trial that fails goes back
                keep_build(branch, kind, k);
                nvs_sim_cut_after_sets(n);
                command(ns, line);
                nvs_sim_clear_faults();
                boot();
                clear_answers();
                command(ns, line);
                kcheck(said(armed ? "trial (seq" : "cached"), "the same command, given again, is taken");
                if (armed) {
                    kcheck(g_reboots == 1, "the trial is restarted onto");
                    kcheck(said_seq() >= (int)s.seq + 1 && said_seq() == (int)seq_of(t), "seq: one more than what was stored by the stop, never back");
                    kcheck(said_seq() >= (int)seq_stop + 1 || seq_stop == 0 || !had_state, "seq counts the tries that were begun (on a tier that has a record)");
                    NextBoot b = next_boot();
                    kcheck(b.trial && b.name == (cmd ? "gamma" : "beta"), "the next start is a trial of the new binding");
                    bus_binding_note_store_vacuous("bus");
                    clear_answers();
                    timer_fire();
                    kcheck(k_view(next_boot()) == s.view, "the trial fails: the board goes back to the old binding");
                } else {
                    if (!(kind == 8 && cmd == 1))   // a partial command merges onto what the tier now reads as: after a stop over a Trial that is the binding before it
                        kcheck(tier_str(t) == newt, "the cached binding is the new one, whole");
                }
            }
        }
        // the commit fails; the power is cut at the commit
        g_kctx = "branch " + std::to_string(branch) + " start " + std::to_string(kind) + "." + std::to_string(k) + " command " + (cmd ? "partial" : "whole") + " commit fails";
        keep_build(branch, kind, k);
        KSnap s = ksnap(t, kind == 8);
        clear_answers();
        nvs_sim_fail_commit(true);
        command(ns, line);
        nvs_sim_clear_faults();
        kcheck(said("not stored"), "a failed commit answers: not stored");
        after_stop(s, "s");
        g_kctx = "branch " + std::to_string(branch) + " start " + std::to_string(kind) + "." + std::to_string(k) + " command " + (cmd ? "partial" : "whole") + " cut at commit";
        keep_build(branch, kind, k);
        clear_answers();
        nvs_sim_cut_at_commit();
        command(ns, line);
        nvs_sim_clear_faults();
        kcheck(said("not stored") && g_reboots == 0, "a cut at the commit: not stored, no restart");
        boot();
        kcheck(tier_str(t) == newt, "a cut at the commit comes after every write: the new binding is stored whole");
        kcheck(latch_of(t) == s.latch, "a cut at the commit: the latch is as before");
    }
}
static void case_a_tier_that_reads_as_none_keeps_reading_as_none(int branch);
static void case_a_command_that_stops_keeps_the_old_binding(int branch) {
    printf("-- a command that stops half way keeps the old binding (branch %d: %s)\n", branch,
           branch == 0 ? "per-device tier" : branch == 1 ? "global tier, per-device Empty" : "global tier cached under a per-device binding");
    g_k.clear(); g_k_lines.clear(); g_k_printed = 0; g_k_runs = 0;
    fflush(stdout);
    int saved_out = dup(1);   // the stand-in logs every refusal: the runs would print them all
    int devnull = open("/dev/null", O_WRONLY);
    dup2(devnull, 1);
    close(devnull);
    for (int kind = 0; kind <= 8; kind++) {
        if (kind < 5 || kind == 8) { if (kind == 8 && branch != 2) continue; keep_cell(branch, kind, 0); }
        else for (int k = 0; k < 24; k++) { int r = keep_build(branch, kind, k); if (r == 2) break; if (r == 1) continue; keep_cell(branch, kind, k); }
    }
    case_a_tier_that_reads_as_none_keeps_reading_as_none(branch);
    fflush(stdout);
    dup2(saved_out, 1);
    close(saved_out);
    for (auto& l : g_k_lines) printf("%s\n", l.c_str());
    printf("   %d stopped commands checked\n", g_k_runs);
    for (auto& e : g_k) { printf("   %6d runs, %5d failed: %s\n", e.second.first, e.second.second, e.first.c_str()); check(e.second.second == 0 && e.second.first > 0, e.first.c_str()); }
}
// the order of the writes of a command, the bookkeeping keys, and seq
static std::string log_keys() {
    std::string out;
    for (size_t i = 0; i < nvs_sim_log_size(); i++) {
        std::string e = nvs_sim_log_entry(i);
        out += (e.compare(0, 4, "set ") == 0 ? e.substr(10) : "[" + e + "]") + " ";
    }
    return out;
}
static void case_command_order_bookkeeping_and_seq() {
    printf("-- the order of a command's writes; the latch keys; seq\n");
    fresh(0);
    confirm_alpha();
    nvs_sim_log_clear();
    command(NS_DEV, LINE_BETA);
    check(log_keys() == "pname pmqtt pstore pdocs state seq name mqtt store docs state ",
          "over a confirmed alpha: the previous-binding keys, state (reverting), seq, the binding keys, state last; no erase; no latch key");
    uint32_t v = 9;
    check(nvs_sim_get_num(TIER_NS, "bus.d.state", &v) && v == 2, "and the stored state is Trial");
    // a tier that has a record: the latch keys are not written, even with three reverts behind it
    keep_build(0, 4, 0);
    nvs_sim_log_clear();
    command(NS_DEV, LINE_BETA);
    check(log_keys().find("reverts") == std::string::npos && log_keys().find("deny") == std::string::npos &&
          log_keys().find("tfp") == std::string::npos && log_keys().find("why") == std::string::npos, "a tier with a record and a latch: no latch key is written");
    check(latch_of('d').compare(0, 2, "3/") == 0, "the reverts stay");
    // a tier with NO state key and old counters behind it: the counters are those of the command (zero), after state reverting
    keep_build(0, 4, 0);
    std::string before = latch_of('d');
    check(before.compare(0, 2, "3/") == 0, "setup: three reverts stored");
    nvs_sim_erase_key(TIER_NS, "bus.d.state");
    nvs_sim_log_clear();
    command(NS_DEV, LINE_BETA);
    // (was: "state seq reverts deny tfp why name mqtt store docs state ": `state` Reverting before seq.  A tier with no `state` key reads as
    // no record, and `state` is written once, last: until then older firmware would read the half-written keys as a binding)
    std::string lk0 = log_keys(), want0 = "seq reverts deny tfp why name mqtt store docs state ";   // (the previous-binding keys of a tier with no record are empty: they may come first)
    check(lk0.size() >= want0.size() && lk0.compare(lk0.size() - want0.size(), want0.size(), want0) == 0 && lk0.find("state ") == lk0.rfind("state "),
          "no state key: the latch keys are written after seq, before the binding keys, and `state` once, last");
    check(latch_of('d') == "0/0/0/", "no state key: the old counters do not come back to life (zero)");
    // seq: a stop after its write, then a second try, is one higher than without the stop (accepted); it never goes back
    fresh(0); confirm_alpha();
    uint32_t seq0 = seq_of('d');
    nvs_sim_fail_after_sets(6);   // pname pmqtt pstore pdocs state seq are written
    command(NS_DEV, LINE_BETA);
    nvs_sim_clear_faults();
    check(seq_of('d') == seq0 + 1, "a stop right after seq's write: seq is one higher");
    boot(); clear_answers();
    command(NS_DEV, LINE_BETA);
    check(said_seq() == (int)seq0 + 2, "the second try shows a number one higher than without the stop");
    fresh(0); confirm_alpha();
    command(NS_DEV, LINE_BETA);
    check(said_seq() == (int)seq0 + 1, "without a stop: one higher than the stored seq");
}
// ===== A tier that reads as no record keeps reading as none until `state` is written last  [CXC-REPOINT-COMMAND-KEEPS-OLD-BINDING] ====
// Four starts of a tier: no `state` key; `state` Empty (0) with counters behind it; `state` Confirmed with empty addresses (an older
// version's first-ever revert); `state` Reverting with an empty `prev`.  The first two read as no record, and so does the last one
// (its `prev` is empty); a command must not write `state` Reverting over the first two, because the older firmware (any state but Empty
// is a stored binding on the current keys) would then read a stopped command's half-written keys as the binding.  The decision is by
// what the KEY holds, not by whether `prev` is empty: the third and the fourth need Reverting first (the third: written; the fourth:
// already there).  Branches as in the sweep above.  Every cut and failure of each; the older firmware's reading of what is left.
// ---------------------------------------------------------------------------------------------------------------------------------
static bool old_firmware_finds_a_record(char t) {   // the rule of the firmware before 2026-12-28: any state but Empty is a stored binding on the current keys
    uint32_t v = 0;
    return nvs_sim_get_num(TIER_NS, tkey(t, "state").c_str(), &v) && v != 0;
}
static const char* NR_KIND[4] = {"no state key", "state Empty", "state Confirmed, empty addresses", "state Reverting, empty prev"};
static void nr_build(int branch, int kind) {
    const char* ns = branch == 0 ? NS_DEV : NS_ALL;
    char t = branch == 0 ? 'd' : 'g';
    fresh(0);
    if (kind == 1) { command(ns, LINE_ALPHA); boot(); bus_binding_note_store_vacuous("bus"); clear_answers(); timer_fire(); boot(); }
    if (kind == 2 || kind == 3) {
        write_empty_confirmed_record(t);
        if (kind == 3) nvs_sim_put_u8(TIER_NS, tkey(t, "state").c_str(), 3);
        boot();
    }
    if (branch == 2) { command(NS_DEV, LINE_DELTA); boot(); bus_binding_note_store_vacuous("bus"); echo(); }
    clear_answers();
}
static void no_record_cell(int branch, int kind) {
    const char* ns = branch == 0 ? NS_DEV : NS_ALL;
    char t = branch == 0 ? 'd' : 'g';
    std::string base = "branch " + std::to_string(branch) + " start '" + NR_KIND[kind] + "'";
    // the setup is what it says it is
    nr_build(branch, kind);
    { uint32_t v = 9; bool has = nvs_sim_get_num(TIER_NS, tkey(t, "state").c_str(), &v);
      kcheck(kind == 0 ? !has : (has && v == (kind == 1 ? 0u : kind == 2 ? 1u : 3u)), "setup: the start is the one it says"); }
    kcheck(tier_str(t) == "-", "setup: the start reads as no record");
    // the writes in order, for the whole command
    g_kctx = base + " order";
    nr_build(branch, kind);
    nvs_sim_log_clear();
    command(ns, LINE_BETA);
    std::string lk = log_keys();
    size_t first_state = lk.find("state "), last_state = lk.rfind("state ");
    if (kind == 0) kcheck(lk == "pname pmqtt pstore pdocs seq reverts deny tfp why name mqtt store docs state ", "no state key: the writes are the previous-binding keys, seq, the latch keys, the binding keys, and `state` once, last");
    if (kind == 2) kcheck(lk == "state seq reverts deny tfp why name mqtt store docs state ", "state Confirmed with empty addresses: `state` Reverting first, then seq, the latch keys, the binding keys, `state` last");
    if (kind == 0 || kind == 1 || kind == 3) kcheck(first_state == last_state && last_state + 6 == lk.size(), "a tier that reads as none: `state` is written once, and last");
    if ((kind == 1 || kind == 3) && branch < 2) kcheck(lk.find("seq") < lk.find(" name ") && lk.find(" name ") != std::string::npos, "seq is written before the binding keys");
    if (kind == 2) kcheck(first_state < last_state, "state Confirmed with empty addresses: `state` is written twice (Reverting, then the new one)");
    // the new binding, whole, for the comparison of a cut at the commit
    nr_build(branch, kind);
    command(ns, LINE_BETA);
    std::string newt = tier_str(t);
    for (int cmd = 0; cmd < 2; cmd++) {
        const char* line = K_LINES[cmd];
        std::string ctx = base + (cmd ? " partial" : " whole");
        nr_build(branch, kind);
        KSnap s = ksnap(t);
        auto after_stop = [&](const char* what) {
            KSnap a = ksnap(t);
            kcheck(a.view == s.view, "the next start is what it was before the command");
            kcheck(a.tier == s.tier && a.tier == "-", "the tier still reads as no record");
            kcheck(a.latch == s.latch, "the latch (reverts, deny, tfp, why) is as before");
            kcheck(a.seq >= s.seq, "seq has not gone back");
            if (kind <= 1) kcheck(!old_firmware_finds_a_record(t), "older firmware finds no record on the tier (state absent or Empty)");
            (void)what;
        };
        for (int fk = 1; fk <= 3; fk++) {
            for (int n = 0; n < 40; n++) {
                g_kctx = ctx + (fk == 1 ? " fail@" : fk == 2 ? " cut@" : " fail-once@") + std::to_string(n);
                nr_build(branch, kind);
                clear_answers();
                int f0 = store_failures();
                if (fk == 1) nvs_sim_fail_after_sets(n); else if (fk == 2) nvs_sim_cut_after_sets(n); else nvs_sim_fail_one_set(n);
                command(ns, line);
                nvs_sim_clear_faults();
                if (store_failures() == f0) { kcheck(n > 0, "setup: the command has more than one write"); break; }
                kcheck(said("not stored") && g_reboots == 0, "a stopped command answers: not stored, no restart");
                // the state of the keys as the stop left them, read before the boot, so that the older firmware's reading is of the store itself
                if (kind <= 1) kcheck(!old_firmware_finds_a_record(t), "older firmware finds no record on the tier (state absent or Empty)");
                after_stop("s");
            }
        }
        // the commit fails: `state` goes back to what reads as none (Empty) for a tier that read as none, Reverting for the others
        g_kctx = ctx + " commit fails";
        nr_build(branch, kind);
        clear_answers();
        nvs_sim_fail_commit(true);
        command(ns, line);
        nvs_sim_clear_faults();
        kcheck(said("not stored") && g_reboots == 0, "a failed commit answers: not stored, no restart");
        { uint32_t v = 9; bool has = nvs_sim_get_num(TIER_NS, tkey(t, "state").c_str(), &v);
          if (kind <= 1) kcheck(has && v == 0, "a failed commit: `state` is put back to Empty on a tier that read as none");
          else if (kind == 2) kcheck(has && v == 3, "a failed commit: `state` is put back to Reverting on a Confirmed record with empty addresses");
          else kcheck(has && v == 3, "a failed commit: `state` stays Reverting"); }
        after_stop("c");
        // the power is cut at the commit: every write is in, the new binding is whole
        g_kctx = ctx + " cut at commit";
        nr_build(branch, kind);
        clear_answers();
        nvs_sim_cut_at_commit();
        command(ns, line);
        nvs_sim_clear_faults();
        kcheck(said("not stored") && g_reboots == 0, "a cut at the commit: not stored, no restart");
        boot();
        if (cmd == 0) kcheck(tier_str(t) == newt, "a cut at the commit: the new binding is stored whole");
        kcheck(latch_of(t) == s.latch, "a cut at the commit: the latch is as before");
    }
}
static void case_a_tier_that_reads_as_none_keeps_reading_as_none(int branch) {
    for (int kind = 0; kind < 4; kind++) no_record_cell(branch, kind);
}

// the cached branch: prev = the binding the tier held, empty when it held none
static void case_cached_branch_keeps_the_binding_before() {
    printf("-- the cached branch: the previous-binding keys hold the binding the tier held\n");
    keep_build(2, 2, 0);   // global alpha, per-device delta
    command(NS_ALL, LINE_BETA);
    check(said("cached") && tstr('g', "name") == "beta" && tstr('g', "pname") == "alpha" && tstr('g', "pmqtt") == A_MQTT, "a global tier that held alpha: prev = alpha");
    keep_build(2, 0, 0);   // global tier with no record
    command(NS_ALL, LINE_BETA);
    check(said("cached") && tstr('g', "name") == "beta" && tstr('g', "pname").empty() && tstr('g', "pmqtt").empty(), "a global tier that held none: prev is empty");
}

// ===== The button's erase: `state` goes first, so a power cut during it never leaves an empty broker address ======================
// The hatch (held 3 to 10 s at the start: the per-device tier is cleared; 10 s and more: both tiers) erases the keys of a tier one by one.
// A cut after any of them must leave the next start on the next tier or the compiled address, or on the binding the tier still holds
// whole, never on an address with an empty part.  Over a confirmed record (with and without a previous binding), a trial, a record that a
// stopped command left (cut after each of its writes), and over a first-ever command that stopped; the other tier empty, or holding a
// confirmed binding.  Only where the build has a button (env native_bus_binding_nvs); the controllers have none.
// ---------------------------------------------------------------------------------------------------------------------------------
#if defined(CXC_ESCAPE_HATCH_PIN) && CXC_ESCAPE_HATCH_PIN >= 0
static void boot_with_button(int polls, int cut_after_erases) {   // a power-on with the button held for `polls` polls of 20 ms
    nvs_sim_power_cycle();
    nvs_sim_hatch_hold(polls);
    if (cut_after_erases >= 0) nvs_sim_cut_after_erases(cut_after_erases);
    bus_binding_reset();
    bus_binding_set_reboot(reboot_rec);
    bus_binding_boot_init(ID, 120);
    bus_binding_control_init(ID, publish_rec);
}
static bool address_is_whole(const NextBoot& b) {
    static const char* known[5] = {"mqtt://192.0.2.10:1883", A_MQTT, B_MQTT, "mqtt://192.0.2.40:1883", "mqtt://192.0.2.50:1883"};
    for (const char* k : known) if (b.mqtt == k) return !b.store.empty() && !b.name.empty();
    return false;
}
static void erase_build(int rec, int n, bool other) {
    fresh(0);
    if (other) { confirm_alpha(NS_ALL); command(NS_ALL, LINE_GAMMA); boot(); bus_binding_note_store_vacuous("bus"); echo(); clear_answers(); }
    if (rec == 0) confirm_alpha(NS_DEV);
    else if (rec == 1) { confirm_alpha(NS_DEV); command(NS_DEV, LINE_BETA); boot(); bus_binding_note_store_vacuous("bus"); echo(); clear_answers(); }
    else if (rec == 2) { command(NS_DEV, LINE_ALPHA); }
    else if (rec == 3 || rec == 4) {
        if (rec == 3) confirm_alpha(NS_DEV);
        nvs_sim_cut_after_sets(n);
        command(NS_DEV, LINE_BETA);
        nvs_sim_clear_faults();
        clear_answers();
    }
}
static void case_the_buttons_erase_cut_after_each_key() {
    printf("-- the button's erase, cut after each key: never an empty address\n");
    g_k.clear(); g_k_lines.clear(); g_k_printed = 0; g_k_runs = 0;
    fflush(stdout);
    int saved_out = dup(1);
    int devnull = open("/dev/null", O_WRONLY);
    dup2(devnull, 1);
    close(devnull);
    static const char* RN[5] = {"confirmed", "confirmed with a previous binding", "trial", "left by a stopped command over a confirmed one", "left by a first-ever command that stopped"};
    for (int rec = 0; rec < 5; rec++) {
        for (int n = 1; n < (rec >= 3 ? 14 : 2); n++) {
            for (int other = 0; other < 2; other++) {
                for (int hold = 0; hold < 2; hold++) {
                    if (rec >= 3) { erase_build(rec, n, other); if (store_failures() == 0 && n > 1) continue; }
                    // the press itself works: no cut, and the tier is gone
                    erase_build(rec, n, other);
                    boot_with_button(hold ? 600 : 200, -1);
                    g_kctx = std::string("record ") + RN[rec] + " cut@" + std::to_string(n) + (other ? " other tier set" : " other tier empty") + (hold ? " long hold" : " short hold");
                    kcheck(!nvs_sim_has(TIER_NS, "bus.d.state") && (!hold || !nvs_sim_has(TIER_NS, "bus.g.state") || other == 0), "setup: the button's erase takes the tier's `state` key");
                    kcheck(nvs_sim_dump(TIER_NS).find("bus.d.") == std::string::npos && (!hold || nvs_sim_dump(TIER_NS).find("bus.g.") == std::string::npos),
                           "an uncut press leaves no key of the tier it cleared (the short press: the per-device tier; the long one: both)");
                    for (int k = 0; k <= 15; k++) {
                        erase_build(rec, n, other);
                        boot_with_button(hold ? 600 : 200, k);
                        NextBoot b = next_boot();   // the next start: no button, the power is back
                        g_kctx = std::string("record ") + RN[rec] + " cut@" + std::to_string(n) + (other ? " other tier set" : " other tier empty") + (hold ? " long hold" : " short hold") + " erase cut after " + std::to_string(k) + " keys";
                        g_k_runs++;
                        kcheck(address_is_whole(b), "the next start is on a whole address: the next tier, the compiled address, or what the tier still holds whole; never an empty part");
                    }
                }
            }
        }
    }
    fflush(stdout);
    dup2(saved_out, 1);
    close(saved_out);
    for (auto& l : g_k_lines) printf("%s\n", l.c_str());
    printf("   %d cut erases checked\n", g_k_runs);
    for (auto& e : g_k) { printf("   %6d runs, %5d failed: %s\n", e.second.first, e.second.second, e.first.c_str()); check(e.second.second == 0 && e.second.first > 0, e.first.c_str()); }
}

// ===== The button's erase that FAILS (no power cut): the next start is never on an address with a part missing ===================
// A flash step that fails (an erase from step n on, an erase that fails once, an erase that fails once and leaves its page dead: the
// keys of that page can be read but not changed until the restart; a failed open; a failed commit), in the short press and in the
// long one, over each record, the other tier empty or set.  The next start must be one of: what it was before the press (the tier
// whole), what it is after a press that worked (the next tier), or the compiled address.  And the board must not say it cleared the
// tier when it did not: bus_binding_button_cleared() is true only when every erase of the press worked, and a failed press says so
// in an error line.  What the board runs in that start (the compiled address) is the same either way.
static void press_build(int rec, int n, bool other) { erase_build(rec, n, other); }
static std::string press_view() { return k_view(next_boot()); }
static std::string tier_keys(char t) {   // every key of one tier with its value, in key order
    std::string all = nvs_sim_dump(TIER_NS), out, pre = std::string("bus.") + t + ".";
    size_t i = 0;
    while (i < all.size()) { size_t j = all.find(';', i); if (j == std::string::npos) j = all.size(); if (all.compare(i, pre.size(), pre) == 0) out += all.substr(i, j - i + 1); i = j + 1; }
    return out;
}
static void case_the_buttons_erase_fails() {
    printf("-- the button's erase fails (no cut): the next start is whole, and the board does not say 'cleared' when it did not\n");
    g_k.clear(); g_k_lines.clear(); g_k_printed = 0; g_k_runs = 0;
    fflush(stdout);
    int saved_out = dup(1);
    int devnull = open("/dev/null", O_WRONLY);
    dup2(devnull, 1);
    close(devnull);
    static const char* RN[5] = {"confirmed", "confirmed with a previous binding", "trial", "left by a stopped command over a confirmed one", "left by a first-ever command that stopped"};
    static const char* FN[6] = {"erase fails from step", "erase fails once at step", "erase fails once at step, its page dead", "open fails at", "commit fails at", "?"};
    struct F { int kind, mod, salt; };
    static const F fs[] = {{1,2,0},{2,2,0},{3,2,0},{3,2,1},{3,3,0},{3,3,1},{3,3,2}};
    for (int rec = 0; rec < 5; rec++) {
        for (int n = 1; n < (rec >= 3 ? 14 : 2); n++) {
            for (int other = 0; other < 2; other++) {
                for (int hold = 0; hold < 2; hold++) {
                    if (rec >= 3) { erase_build(rec, n, other); if (store_failures() == 0 && n > 1) continue; }
                    // the three starts that are allowed: no press, a short press that worked, a long one that worked
                    press_build(rec, n, other); std::string v0 = press_view();
                    press_build(rec, n, other); boot_with_button(200, -1); std::string v1 = press_view();
                    press_build(rec, n, other); boot_with_button(600, -1); std::string v2 = press_view();
                    for (int fi = 0; fi < 7 + 2 + 2; fi++) {
                        int kind = fi < 7 ? fs[fi].kind : fi < 9 ? 4 : 5;   // 0..6 erase faults; 7,8 open at 0,1; 9,10 commit at 0,1
                        int steps = fi < 7 ? 15 : 1;
                        for (int k = 0; k < steps; k++) {
                            press_build(rec, n, other);
                            nvs_sim_power_cycle();
                            if (fi < 7) nvs_sim_erase_fault(k, fs[fi].kind, fs[fi].mod, fs[fi].salt);
                            else if (fi < 9) nvs_sim_fail_rw_open_at(fi - 7);
                            else nvs_sim_fail_commit_at(fi - 9);
                            nvs_sim_hatch_hold(hold ? 600 : 200);
                            std::string gl_before = tier_keys('g');
                            int errs0 = g_host_log_error_count, fails0 = store_failures(), opens0 = nvs_sim_failed_opens();
                            bus_binding_reset(); bus_binding_set_reboot(reboot_rec); bus_binding_boot_init(ID, 120); bus_binding_control_init(ID, publish_rec);
                            bool faulted = store_failures() > fails0 || nvs_sim_failed_opens() > opens0;
                            std::string ran = k_view(now_boot());
                            bool said_cleared = bus_binding_button_cleared();
                            int errs = g_host_log_error_count - errs0;
                            std::string ctx = std::string("record ") + RN[rec] + " cut@" + std::to_string(n) + (other ? " other tier set" : " other tier empty") + (hold ? " long hold: " : " short hold: ")
                                + (fi < 7 ? std::string(FN[fs[fi].kind - 1]) + " " + std::to_string(k) + (fs[fi].kind == 3 ? " pages " + std::to_string(fs[fi].mod) + "/" + std::to_string(fs[fi].salt) : "") : fi < 9 ? std::string(FN[3]) + " " + std::to_string(fi - 7) : std::string(FN[4]) + " " + std::to_string(fi - 9));
                            (void)kind;
                            g_kctx = ctx;
                            std::string next = press_view();
                            g_k_runs++;
                            kcheck(next == v0 || next == v1 || (hold && next == v2), "the next start after a press whose flash step failed: the tier whole, the next tier, or the compiled address; never a part missing");
                            kcheck(ran.find("|mqtt://192.0.2.10:1883|") != std::string::npos, "the start of the press itself is on the compiled address, failed or not");
                            bool first_failed = fi < 7 ? k <= 13 : (fi == 7 || fi == 9);   // the failing step is inside the per-device tier's erase
                            if (hold && first_failed) kcheck(tier_keys('g') == gl_before, "the long press takes the global tier only when the per-device erase worked: after a failed first erase the global tier is untouched");
                            kcheck(said_cleared == !faulted, "the board says the tier was cleared only when every erase of the press worked");
                            kcheck(faulted ? errs >= 1 : errs == 0, "a press whose flash step failed says so in an error line (and one that worked does not)");
                        }
                    }
                }
            }
        }
    }
    fflush(stdout);
    dup2(saved_out, 1);
    close(saved_out);
    for (auto& l : g_k_lines) printf("%s\n", l.c_str());
    printf("   %d presses with a failing step checked\n", g_k_runs);
    for (auto& e : g_k) { printf("   %6d runs, %5d failed: %s\n", e.second.first, e.second.second, e.first.c_str()); check(e.second.second == 0 && e.second.first > 0, e.first.c_str()); }
}
#else
static void case_the_buttons_erase_cut_after_each_key() { printf("-- the button's erase: not in this setting (the controllers have no button)\n"); }
static void case_the_buttons_erase_fails() { printf("-- the button's erase that fails: not in this setting (the controllers have no button)\n"); }
#endif

struct Gen {
    std::vector<std::pair<TSnap, TSnap>> snaps;   // the store at EVERY restart of the last event
    int gap_at = -1;               // how many answers were said when the second event got in
    bool gap_fired = false;        // the second event got in (the gap was reached)
    char gap_kind = 0, gap_ev = 0; // the gap of the last event: A answer, R restart; and the event that gets in
    std::string start, order, fault;
    std::string before;            // store_view() just before the trial now running (or last armed) was armed
    std::string bf[2];             // per tier (d, g): the same, for the trial of that tier
    bool bfe[2] = {false, false};  // the tier held nothing then: a revert makes it Empty, and the board falls to the next tier
    char trial_tier = 'd';
    bool expect_trial = false;     // ... and that tier is itself a trial (the single-trial rule is per tier: a command on the other tier may have been taken)
    std::string expect_revert;     // what the next boot must be after a revert in the last event, worked out before it ran
    bool pl_echo = false, pl_store = false;   // the echo, and the success of the store plane, were noted in this boot (E, K, C)
    bool proven = false;           // both planes held in this boot
    std::vector<std::string> known;   // whole bindings
    std::string answers;           // the answers of the last event, joined
    int reboots = 0;
    bool hit = false;              // an injected fault was reached during the last event
    bool restarted_justified = true;
    std::string why_not;
    char ev = 0;
    bool was_trial = false;
    bool proven_before = false;    // both planes had held in this boot before the last event
    TSnap snap_d, snap_g;          // the store at the restart
    bool snapped = false;
    char target = 'd';
    bool r8_pending = false;       // the last event was a command whose store stopped: the next boot must be what it was before it
    std::string r8_before;
};
static Gen G;
static int g_gen_runs = 0, g_gen_failed = 0;
static int g_rule_checked[9], g_rule_failed[9];
static bool g_required = false;   // the store plane must be genuinely exercised (config:http): the echo alone does not confirm
static std::vector<std::string> g_gen_failures;

static bool is_known(const std::string& t) { for (auto& k : G.known) if (k == t) return true; return false; }
static void learn(const std::string& t) { if (!is_known(t)) G.known.push_back(t); }
static void after_boot() { if (!g_required) bus_binding_note_store_vacuous("bus"); G.proven = false; G.pl_echo = G.pl_store = false; }
// both planes held: the broker's echo, and under config:http the store's success first
static void both_planes() { if (g_required) bus_binding_note_store_ok(); echo(); }

static std::string line_of_active() {
    std::string n = bus_binding_active_name();
    return n == "beta" ? LINE_BETA : n == "gamma" ? LINE_GAMMA : n == "delta" ? LINE_DELTA : LINE_ALPHA;
}
// a command that gets in during another writer's gap: what it stored is whole from now on, and the binding before its trial is known
static void nested_command(const char* ns, const std::string& line, char tier) {
    std::string vb = store_view();
    int n0 = g_nstatus;
    command(ns, line.c_str());
    bool trial = false, cached = false;
    for (int i = n0; i < g_nstatus; i++) {
        if (g_status[i].find("trial (seq") != std::string::npos) trial = true;
        if (g_status[i].find("cached") != std::string::npos) cached = true;
    }
    TSnap t = read_tier(tier);
    if ((trial || cached) && (t.state == 1 || t.state == 2)) learn(tup_of(t));
    if (trial) {
        int ti = tier == 'g';
        G.bf[ti] = vb;
        G.bfe[ti] = vb.compare(0, 2, tier == 'd' ? "2:" : "3:") != 0;
    }
}
static int g_gap_cut = 0;            // c, d, p, q: the restart cuts the command's store after this many writes; -1: at its commit
static bool g_gap_cut_reached = false;   // ... and the cut was reached (the command wrote that far)
static int g_nested_failed = 0;      // store steps that failed in the cut command (not the writer's own: the rules look at those)
// a command that gets in during the revert's answer or restart and is cut, as the restart would cut it
static void cut_command(const char* ns, const char* line, char tier) {
    int f0 = store_failures();
    if (g_gap_cut >= 0) nvs_sim_cut_after_sets(g_gap_cut); else nvs_sim_cut_at_commit();
    nested_command(ns, line, tier);
    TSnap t = read_tier(tier);   // what the cut left: a whole stored trial (cut at its commit) is a whole binding, otherwise no record
    if (t.state == 1 || t.state == 2) learn(tup_of(t));
    g_nested_failed = store_failures() - f0;
    g_gap_cut_reached = g_nested_failed > 0;
}
static void gap_fire() {
    G.gap_fired = true;
    G.gap_at = g_nstatus;     // the answers up to here are the writer's own
    nvs_sim_clear_faults();   // the writer's fault is over: the second event finds the store working
    switch (G.gap_ev) {
        case 'e': echo(); break;
        case 'k': bus_binding_note_store_ok(); break;
        case 'v': bus_binding_note_store_vacuous("bus"); break;
        case 'g': nested_command(NS_DEV, LINE_GAMMA, 'd'); break;
        case 'a': nested_command(NS_DEV, line_of_active(), 'd'); break;
        case 'o': nested_command(NS_ALL, LINE_DELTA, 'g'); break;
        case 'b': nested_command(NS_ALL, line_of_active(), 'g'); break;
        case 'w': timer_task_fire(); break;
        case 'l': if (nvs_sim_timer_exists()) { nvs_sim_timer_force_arm(); timer_task_fire(); } break;
        case 'n': bus_binding_note_reason("store-http-404"); break;
        case 'c': cut_command(NS_DEV, LINE_GAMMA, 'd'); break;
        case 'd': cut_command(NS_ALL, LINE_DELTA, 'g'); break;
        case 'p': cut_command(NS_DEV, LINE_PARTIAL, 'd'); break;
        case 'q': cut_command(NS_ALL, LINE_PARTIAL, 'g'); break;
    }
}

static void gen_boot() { boot(); after_boot(); }

static void gen_fail(int rule, const char* msg);
static void apply_event(char e, int kind, int n) {
    G.ev = e; G.snapped = false; G.hit = false; G.why_not.clear(); G.r8_pending = false;
    g_nested_failed = 0; g_gap_cut_reached = false;
    clear_answers();
    G.snaps.clear(); G.gap_fired = false; G.gap_at = -1;
    g_on_every_reboot = []() {
        TSnap d = read_tier('d'), g = read_tier('g');
        if (!G.snapped) { G.snap_d = d; G.snap_g = g; G.snapped = true; }
        G.snaps.push_back(std::make_pair(d, g));
    };
    if (G.gap_kind == 'A') g_hooks.push_back(gap_fire);
    if (G.gap_kind == 'R') g_on_reboot = gap_fire;
    NvsSimStats b = nvs_sim_stats();
    std::string vb = store_view();
    G.was_trial = bus_binding_active_is_trial();
    G.proven_before = G.proven;
    if (kind == 1) nvs_sim_fail_after_sets(n);
    if (kind == 2) nvs_sim_cut_after_sets(n);
    if (kind == 3) nvs_sim_fail_commit(true);
    if (kind == 4) nvs_sim_cut_at_commit();
    G.target = (e == 'O') ? 'g' : 'd';
    std::string tier_before = tier_str_after_a_stop(G.target);
    TSnap rec_b = read_tier(G.target);   // the tier's record as it is before the event (a stored Trial that the event leaves alone is not the event's own)
    std::string rec_before = tup_of(rec_b) + "/" + std::to_string(rec_b.state) + "/" + tup(rec_b.pname, rec_b.pmqtt, rec_b.pstore, rec_b.pdocs);
    if (e == 'W' || e == 'L') {
        // a revert goes back to what the board ran on before the trial was armed; when the tier held nothing then, the tier goes
        // Empty and the board falls to the next tier (as the store holds it NOW) or to the compiled address
        int ti = bus_binding_active_source() == 3 ? 1 : 0;
        G.trial_tier = ti ? 'g' : 'd';
        G.expect_revert = G.bf[ti];
        G.expect_trial = false;
        if (G.bfe[ti]) {
            G.expect_revert = "1:" + std::string(COMPILED_TUPLE);
            if (G.trial_tier == 'd') {
                std::string gt; int gs;
                if (tier_record('g', &gt, &gs)) { G.expect_revert = "3:" + gt; G.expect_trial = gs == 2; }
            }
        }
    }
    if (e == 'S') command(NS_DEV, LINE_GAMMA);
    else if (e == 'O') command(NS_ALL, LINE_DELTA);
    else if (e == 'P') command(NS_DEV, LINE_PARTIAL);
    else if (e == 'W') timer_fire();
    else if (e == 'L') { if (nvs_sim_timer_exists()) { nvs_sim_timer_force_arm(); timer_fire(); } }
    else if (e == 'C') { both_planes(); G.pl_echo = G.pl_store = true; if (G.was_trial) G.proven = true; }
    else if (e == 'E') { echo(); G.pl_echo = true; if (G.was_trial && (G.pl_store || !g_required)) G.proven = true; }
    else if (e == 'K') { bus_binding_note_store_ok(); G.pl_store = true; if (G.was_trial && G.pl_echo) G.proven = true; }
    else if (e == 'N') bus_binding_note_reason("store-http-404");
    NvsSimStats a = nvs_sim_stats();
    G.hit = (a.failed_sets + a.failed_erases + a.failed_commits) - g_nested_failed > (b.failed_sets + b.failed_erases + b.failed_commits);
    G.reboots = g_reboots;
    G.answers.clear();
    for (int i = 0; i < g_nstatus; i++) G.answers += g_status[i] + " ; ";
    bool cut = (kind == 2 || kind == 4) && G.hit;
    nvs_sim_clear_faults();
    // rule 8: a command whose store stopped (a write failed, the power was cut, the commit failed) leaves the board's next boot, and
    // the tier it was for, as they were before it.  Not a power cut at the commit (kind 4): every write was in by then, and the new
    // binding is stored whole.  Not when a second event got in and stored something of its own.
    if ((e == 'S' || e == 'O' || e == 'P') && (kind >= 1 && kind <= 3) && G.hit && !G.gap_fired && !said("trial (seq") && !said("cached")) {
        g_rule_checked[8]++;
        if (store_view() != vb || tier_str_after_a_stop(G.target) != tier_before) gen_fail(8, ("a command that did not store changed the store: it read " + vb + " and the tier " + tier_before + ", now " + store_view() + " and " + tier_str_after_a_stop(G.target)).c_str());
        G.r8_pending = true; G.r8_before = vb;
    }
    // what a command stored is a whole binding from now on
    bool is_cmd = e == 'S' || e == 'O' || e == 'P';   // (a command that got in during another writer's gap was noted by nested_command)
    if (is_cmd && (said("trial (seq") || said("cached"))) {
        TSnap t = read_tier(G.target);
        if (t.state == 1 || t.state == 2) learn(tup_of(t));
    }
    if (is_cmd && said("trial (seq")) {
        int ti = G.target == 'g';
        G.bf[ti] = vb;
        G.bfe[ti] = vb.compare(0, 2, G.target == 'd' ? "2:" : "3:") != 0;
    }
    if ((cut || G.hit) && (e == 'S' || e == 'O' || e == 'P')) {
        // a command that was cut or whose store failed: what it left is whole (the `state` key is written last) or not a record;
        // a stored trial is a whole binding of the command, answered or not
        TSnap t = read_tier(G.target);
        if (t.state == 1 || t.state == 2) learn(tup_of(t));
        std::string rec_after = tup_of(t) + "/" + std::to_string(t.state) + "/" + tup(t.pname, t.pmqtt, t.pstore, t.pdocs);
        if (t.state == 2 && rec_after != rec_before) { int ti = G.target == 'g'; G.bf[ti] = vb; G.bfe[ti] = vb.compare(0, 2, G.target == 'd' ? "2:" : "3:") != 0; }
    }
    g_hooks.clear(); g_on_reboot = nullptr; g_on_every_reboot = nullptr;
    if (G.reboots > 0 || cut) gen_boot();
}

static void gen_fail(int rule, const char* msg) {
    g_rule_failed[rule]++;
    g_gen_failed++;
    if (g_rule_failed[rule] <= 3)   // the first three of each rule
        g_gen_failures.push_back(std::string("rule ") + std::to_string(rule) + " " + msg + " | start " + G.start + " order " + G.order +
                                 " fault " + G.fault + (G.gap_kind ? std::string(" gap ") + G.gap_kind + G.gap_ev : std::string()) + " | said: " + G.answers);
}
// The answers of the last event that say what was stored, in order: C "bus=X confirmed", R "bus REVERTED from X: ...", T "bus=X trial (seq n)".
struct Said { char kind; std::string name; };
static std::vector<Said> decisive_answers() {
    std::vector<Said> out;
    for (int i = 0; i < g_nstatus; i++) {
        const std::string& a = g_status[i];
        size_t r = a.find("REVERTED from ");
        size_t c = a.find(" confirmed");
        size_t t = a.find(" trial (seq");
        size_t b = a.find("bus=");
        if (r != std::string::npos) {
            size_t e = a.find(':', r);
            out.push_back({'R', a.substr(r + 14, e == std::string::npos ? std::string::npos : e - r - 14)});
        } else if (c != std::string::npos && b != std::string::npos && b < c) out.push_back({'C', a.substr(b + 4, c - b - 4)});
        else if (t != std::string::npos && b != std::string::npos && b < t) out.push_back({'T', a.substr(b + 4, t - b - 4)});
    }
    return out;
}
static bool restart_ok_command(const TSnap& tier, const std::string& said_all) {
    return said_all.find("trial (seq") != std::string::npos && tier.state == 2 && !tier.mqtt.empty() && !tier.store.empty();
}
// a revert's restart: the store holds the previous binding whole (state 1 with cur == prev, or the tier Empty), or the record is gone
static bool restart_ok_revert(const TSnap& d, const TSnap& g, const std::string& said_all) {
    bool stored_revert = false, gone = false;
    for (int i = 0; i < 2; i++) {
        const TSnap& q = i ? g : d;
        if (q.state == 1 && tup(q.name, q.mqtt, q.store, q.docs) == tup(q.pname, q.pmqtt, q.pstore, q.pdocs)) stored_revert = true;
        if (q.state == 0) stored_revert = true;   // a revert to nothing: the tier is Empty
        if (q.state == -1) gone = true;
    }
    // In the Arduino setting a revert that the timer's task runs (another task getting in) publishes nothing: the restart of such a
    // revert has no "reverted" answer to match.  Every other revert of that setting does publish (the tick's).
    bool silent_ok = ARDUINO_SEAM && (G.gap_ev == 'w' || G.gap_ev == 'l');
    bool said_r = said_all.find("REVERTED") != std::string::npos;
    return (stored_revert || gone) && (said_r || silent_ok) ? true : (gone && !said_r);
}
static void gen_check_rules() {
    std::string said_all = G.answers;
    NextBoot nb = next_boot();
    std::string view = boot_view();
    char t = G.target;
    std::vector<Said> dec = decisive_answers();
    char last = dec.empty() ? 0 : dec.back().kind;
    // a trial armed on the other tier before this confirm, in the same event: the per-device tier wins at the next boot, so the
    // board may start on that trial and the confirmed X is the stored record of the tier it does not run on
    bool shadowed = false;
    for (size_t i = 0; i + 1 < dec.size(); i++)
        if (dec[i].kind == 'T' && nb.trial && nb.name == dec[i].name) shadowed = true;
    // rule 1 (on the LAST answer that says what was stored: a later answer may say something else, rule 7 reads that)
    if (last == 'C') {
        g_rule_checked[1]++;
        const std::string& x = dec.back().name;
        if (!shadowed && (nb.trial || nb.name != x || !is_known(view.substr(2)))) gen_fail(1, ("confirmed " + x + " but the next boot is " + view + (nb.trial ? " (a trial)" : "")).c_str());
    }
    // rule 2
    if (last == 'R') {
        g_rule_checked[2]++;
        if ((nb.trial && !G.expect_trial) || view != G.expect_revert) gen_fail(2, ("reverted but the next boot is " + view + (nb.trial ? " (a trial)" : "") + " and it should be " + G.expect_revert).c_str());
    }
    // rule 7: after "reverted from X", no later "X confirmed" of the same trial; and the next boot is what the last answer said
    if (!dec.empty()) {
        g_rule_checked[7]++;
        for (size_t i = 0; i < dec.size(); i++) {
            if (dec[i].kind != 'R') continue;
            for (size_t j = i + 1; j < dec.size() && dec[j].kind != 'T'; j++)
                if (dec[j].kind == 'C' && dec[j].name == dec[i].name) { gen_fail(7, ("reverted from " + dec[i].name + " and then confirmed it").c_str()); i = dec.size(); break; }
        }
        if (last == 'T' && (!nb.trial || nb.name != dec.back().name)) gen_fail(7, ("the last answer was a trial of " + dec.back().name + " but the next boot is " + view + (nb.trial ? " (a trial)" : "")).c_str());
        if (last == 'C' && !shadowed && (nb.trial || nb.name != dec.back().name)) gen_fail(7, ("the last answer was confirmed " + dec.back().name + " but the next boot is " + view + (nb.trial ? " (a trial)" : "")).c_str());
        if (last == 'R' && ((nb.trial && !G.expect_trial) || view != G.expect_revert)) gen_fail(7, ("the last answer was a revert but the next boot is " + view + (nb.trial ? " (a trial)" : "")).c_str());
    }
    // rule 3 (the writer's own answers: a second event that got in after its failure may retry and succeed)
    std::string said_w;
    for (int i = 0; i < g_nstatus && (G.gap_at < 0 || i < G.gap_at); i++) said_w += g_status[i] + " ; ";
    if (G.hit && (said_w.find(" confirmed") != std::string::npos || said_w.find("REVERTED") != std::string::npos)) {
        g_rule_checked[3]++;
        gen_fail(3, "answered confirmed or reverted although a store step failed in that event");
    } else if (G.hit) g_rule_checked[3]++;
    // rule 4 (a trial is checked too: it is one whole binding, never a mix of the trial's and the previous binding)
    {
        g_rule_checked[4]++;
        if (nb.mqtt.empty() || nb.store.empty() || nb.name.empty()) gen_fail(4, ("an empty address or name: " + view).c_str());
        else if (!is_known(view.substr(2))) gen_fail(4, ("not one whole binding: " + view).c_str());
    }
    // rule 5: the restart of the last event, against the store as it was when it was asked
    if (G.reboots > 0) {
        g_rule_checked[5]++;
        bool ok = false;
        if (G.snapped && G.gap_fired) {
            // a second event got in: it may have stored a trial or a revert of its own; every restart must be for one of them
            ok = !G.snaps.empty();
            for (auto& sn : G.snaps)
                if (!(restart_ok_command(sn.first, said_all) || restart_ok_command(sn.second, said_all) || restart_ok_revert(sn.first, sn.second, said_all))) ok = false;
        } else if (G.snapped) {
            if (G.ev == 'S' || G.ev == 'P') ok = restart_ok_command(G.snap_d, said_all);
            else if (G.ev == 'O') ok = restart_ok_command(G.snap_g, said_all);
            else ok = restart_ok_revert(G.snap_d, G.snap_g, said_all);
        }
        if (!ok) gen_fail(5, "a restart that is not for a stored trial, a stored revert or a record that is gone");
    }
    // rule 6
    if (G.proven_before && (G.ev == 'W' || G.ev == 'L')) {
        g_rule_checked[6]++;
        if (G.reboots > 0 || said_all.find("REVERTED") != std::string::npos) gen_fail(6, "a revert after both planes held");
    }
    // rule 8, as the code itself reads the store at its next boot
    if (G.r8_pending) {
        g_rule_checked[8]++;
        if (view != G.r8_before) gen_fail(8, ("a command that did not store, and the next boot is " + view + " and not " + G.r8_before).c_str());
    }
    (void)t;
}

static void gen_start(int s) {
    G.known.clear();
    learn(tup("alpha", A_MQTT, A_STORE, A_STORE)); learn(tup("beta", B_MQTT, B_STORE, B_STORE)); learn(COMPILED_TUPLE);
    learn(tup("gamma", "mqtt://192.0.2.40:1883", "http://192.0.2.40:8420", "http://192.0.2.40:8420"));
    learn(tup("delta", "mqtt://192.0.2.50:1883", "http://192.0.2.50:8420", "http://192.0.2.50:8420"));
    G.proven = false; G.bf[0] = G.bf[1] = "1:" + std::string(COMPILED_TUPLE); G.bfe[0] = G.bfe[1] = false;
    static const char* names[] = {"empty", "confirmed-d", "confirmed-g", "first-trial-d", "first-trial-g", "trial-d", "trial-d-history", "trial-g"};
    G.start = names[s];
    if (s == 5 || s == 6) { setup_trial(s == 6); gen_boot(); G.bf[0] = "2:" + tup("alpha", A_MQTT, A_STORE, A_STORE); G.proven = false; return; }
    fresh(0);
    after_boot();
    clear_answers();
    if (s == 0) return;
    if (s == 2 || s == 7) { command(NS_ALL, LINE_ALPHA); boot(); after_boot(); both_planes(); }
    if (s == 1) { command(NS_DEV, LINE_ALPHA); boot(); after_boot(); both_planes(); }
    if (s == 7) { G.bf[1] = store_view(); command(NS_ALL, LINE_BETA); boot(); after_boot(); }
    if (s == 3) { G.bf[0] = store_view(); G.bfe[0] = true; command(NS_DEV, LINE_ALPHA); boot(); after_boot(); }
    if (s == 4) { G.bf[1] = store_view(); G.bfe[1] = true; command(NS_ALL, LINE_ALPHA); boot(); after_boot(); }
    clear_answers();
    if (s == 1) G.bf[0] = store_view();
    if (s == 2) G.bf[1] = store_view();
}

static const char* rn[] = {"", "an answer confirmed X means the next boot is X, not a trial",
        "an answer reverted means the next boot is the binding before", "no confirmed or reverted answer after a failed store",
        "a next boot is one whole binding, with addresses (a trial too)", "a restart only for a stored trial, a stored revert, or a record that is gone",
        "after both planes held, a revert call does nothing",
        "once reverted was said, no later confirmed for the same trial, and the next boot is what the last answer said",
        "after a command whose store stopped (a failed write, a failed commit, a cut), the next boot is what it was before the command"};
static int g_gap_runs[6][2][14], g_gap_reached[6][2][14], g_gap_failed[6][2][14];
static const char kWriters[] = "SOPCWL";
static const char kGapKinds[] = "AR";
static const char kGapEvents[] = "ekvgaobwlncdpq";   // the first ten run to their end; the last four are cut (c d p q)
static const char kCutEvents[] = "cdpq";
static void run_order(int s, const std::string& order, int pos, int kind, int n, bool* hit, char gk = 0, char ge = 0) {
    gen_start(s);
    int failed_before = g_gen_failed;
    char fb[40];
    snprintf(fb, sizeof(fb), kind == 0 ? "none" : kind == 1 ? "fail@%d(%d)" : kind == 2 ? "cut@%d(%d)" : kind == 3 ? "commit-fail@%d" : "commit-cut@%d", kind == 1 || kind == 2 ? n : pos, pos);
    G.order = order; G.fault = fb;
    for (int i = 0; i < (int)order.size(); i++) {
        bool last = i + 1 == (int)order.size();
        G.gap_kind = last ? gk : 0; G.gap_ev = last ? ge : 0;
        apply_event(order[i], i == pos ? kind : 0, n);
        if (i == pos && hit) *hit = G.hit;
        if (last) gen_check_rules();
    }
    g_gen_runs++;
    if (gk) {
        int w = (int)(strchr(kWriters, order.back()) - kWriters), k = (int)(strchr(kGapKinds, gk) - kGapKinds), e = (int)(strchr(kGapEvents, ge) - kGapEvents);
        g_gap_runs[w][k][e]++;
        if (G.gap_fired) g_gap_reached[w][k][e]++;
        if (g_gen_failed > failed_before) g_gap_failed[w][k][e]++;
    }
    G.gap_kind = 0; G.gap_ev = 0;
}

static void case_every_order_of_events() {
    printf("-- every order of up to four events, from each start, with each fault at each position\n");
    fflush(stdout);
    int saved_out = dup(1);
    int devnull = open("/dev/null", O_WRONLY);
    dup2(devnull, 1);   // the stand-in logs every refusal; a million runs would print them all
    close(devnull);
    static const char ev[] = "SOPWLCN";
    const int nev = 7;
    for (int s = 0; s < 8; s++) {
        std::vector<std::string> orders;
        std::vector<std::string> cur = {""};
        for (int len = 1; len <= 4; len++) {
            std::vector<std::string> nxt;
            for (auto& o : cur) for (int k = 0; k < nev; k++) nxt.push_back(o + ev[k]);
            for (auto& o : nxt) orders.push_back(o);
            cur = nxt;
        }
        for (auto& o : orders) {
            // N changes nothing but the reason a LATER revert gives, so it is placed only directly before a W or an L
            bool skip = false;
            for (size_t i = 0; i < o.size(); i++)
                if (o[i] == 'N' && !(i + 1 < o.size() && (o[i + 1] == 'W' || o[i + 1] == 'L'))) skip = true;
            if (skip) continue;
            run_order(s, o, -1, 0, 0, nullptr);
            for (int pos = 0; pos < (int)o.size(); pos++) {
                for (int kind = 1; kind <= 2; kind++) {
                    for (int n = 0; n < 24; n++) {
                        bool hit = false;
                        run_order(s, o, pos, kind, n, &hit);
                        if (!hit) break;
                    }
                }
                bool hit = false;
                run_order(s, o, pos, 3, 0, &hit);
                if (hit) run_order(s, o, pos, 4, 0, nullptr);
            }
        }
    }
    fflush(stdout);
    dup2(saved_out, 1);
    close(saved_out);
    printf("   %d runs\n", g_gen_runs);
    for (auto& f : g_gen_failures) printf("   %s\n", f.c_str());
    for (int r = 1; r <= 8; r++) {
        printf("   rule %d: %d runs checked, %d failed\n", r, g_rule_checked[r], g_rule_failed[r]);
        check(g_rule_failed[r] == 0 && g_rule_checked[r] > 0, rn[r]);
    }
}

// The gap runs: an order of up to two events, then a writer (S O P C W L), with a second event getting in during the writer's
// answer (A) or its restart (R), for each of the ten events above.  The store plane is not required (the echo alone confirms)
// or required (config:http: the success note is needed too).  The store works, or fails or is cut at each write and at the
// commit of the writer (the fault is on until the order ends, so it can reach the second event too).  A confirm has no
// restart: the R gap of C is never reached, and the table says so.
static void case_gaps(int s) {
    printf("-- gap runs, start %d: a second event during a writer's answer or restart\n", s);
    fflush(stdout);
    int saved_out = dup(1);
    int devnull = open("/dev/null", O_WRONLY);
    dup2(devnull, 1);
    close(devnull);
    static const char ev[] = "SOPWLCNEK";
    const int nev = 9;
    std::vector<std::string> prefixes = {""};
    for (int a = 0; a < nev; a++) { prefixes.push_back(std::string(1, ev[a])); for (int b = 0; b < nev; b++) prefixes.push_back(std::string(1, ev[a]) + ev[b]); }
    for (int mode = 0; mode < 2; mode++) {
        g_required = mode == 1;
        for (auto& pre : prefixes) {
            for (const char* w = kWriters; *w; w++) {
                std::string o = pre + *w;
                bool skip = false;
                for (size_t i = 0; i < o.size(); i++)
                    if (o[i] == 'N' && !(i + 1 < o.size() && (o[i + 1] == 'W' || o[i + 1] == 'L'))) skip = true;
                if (skip) continue;
                int last = (int)o.size() - 1;
                for (const char* gk = kGapKinds; *gk; gk++) {
                    for (const char* ge = kGapEvents; *ge && !strchr(kCutEvents, *ge); ge++) {
                        run_order(s, o, -1, 0, 0, nullptr, *gk, *ge);
                        for (int n = 0; n < 24; n++) {   // the writer's store fails at its write n (a cut is a power loss: no second event comes)
                            bool hit = false;
                            run_order(s, o, last, 1, n, &hit, *gk, *ge);
                            if (!hit) break;
                        }
                        run_order(s, o, last, 3, 0, nullptr, *gk, *ge);   // or at its commit
                    }
                    if (*w != 'W' && *w != 'L') continue;
                    // the revert as writer, stored: a command gets in and its store is cut after each of its writes, then at its commit
                    for (const char* ge = kCutEvents; *ge; ge++) {
                        for (int n = 0; n < 32; n++) {
                            g_gap_cut = n;
                            run_order(s, o, -1, 0, 0, nullptr, *gk, *ge);
                            if (!g_gap_cut_reached) break;
                        }
                        g_gap_cut = -1;
                        run_order(s, o, -1, 0, 0, nullptr, *gk, *ge);
                    }
                }
            }
        }
    }
    g_required = false;
    fflush(stdout);
    dup2(saved_out, 1);
    close(saved_out);
    printf("   %d runs\n", g_gen_runs);
    for (auto& f : g_gen_failures) printf("   %s\n", f.c_str());
    for (int r = 1; r <= 8; r++) {
        printf("   rule %d: %d runs checked, %d failed\n", r, g_rule_checked[r], g_rule_failed[r]);
        check(g_rule_failed[r] == 0, rn[r]);
    }
    check(g_rule_checked[7] > 0, "rule 7 was checked");
    // for every pair of a writer and the event that gets in: how many runs, in how many the gap was reached, in how many a rule failed
    for (int w = 0; w < 6; w++)
        for (int k = 0; k < 2; k++)
            for (int e = 0; e < 14; e++)
                printf("   GAP start %d writer %c gap %c event %c: %d runs, %d reached, %d failed\n", s, kWriters[w], kGapKinds[k], kGapEvents[e],
                       g_gap_runs[w][k][e], g_gap_reached[w][k][e], g_gap_failed[w][k][e]);
}


// ===== The glue file shared by the displays and the Arduino controllers =====================================================

// ---- records as the controllers' Arduino Preferences wrote them (boards in the field hold these) ------------------------
// Preferences (arduino-esp32 2.0.14, libraries/Preferences/src/Preferences.cpp): begin(name, false) is nvs_open(name,
// NVS_READWRITE); putUChar is nvs_set_u8 and then nvs_commit; putUInt is nvs_set_u32 and then nvs_commit; putString is
// nvs_set_str and then nvs_commit; end() is nvs_close.  These four helpers do exactly those calls, with the stand-in's API.
static nvs_handle_t g_pf = 0;
static void pf_begin() { nvs_flash_init(); nvs_open(TIER_NS, NVS_READWRITE, &g_pf); }
static void pf_u8(const std::string& k, uint8_t v) { nvs_set_u8(g_pf, k.c_str(), v); nvs_commit(g_pf); }
static void pf_u32(const std::string& k, uint32_t v) { nvs_set_u32(g_pf, k.c_str(), v); nvs_commit(g_pf); }
static void pf_str(const std::string& k, const char* v) { nvs_set_str(g_pf, k.c_str(), v); nvs_commit(g_pf); }
static void pf_end() { nvs_close(g_pf); }
struct PfRec {
    int state;   // 0 Empty, 1 Confirmed, 2 Trial
    const char *name, *mqtt, *store, *docs, *pname, *pmqtt, *pstore, *pdocs;
    uint32_t seq, reverts, deny, tfp;
    const char* why;
};
// the order of the controllers' own old store_record: `state` first, then the binding, the previous binding, the numbers, why
static void pf_write_tier(char t, const PfRec& r) {
    pf_begin();
    pf_u8(tkey(t, "state"), (uint8_t)r.state);
    pf_str(tkey(t, "name"), r.name); pf_str(tkey(t, "mqtt"), r.mqtt); pf_str(tkey(t, "store"), r.store); pf_str(tkey(t, "docs"), r.docs);
    pf_str(tkey(t, "pname"), r.pname); pf_str(tkey(t, "pmqtt"), r.pmqtt); pf_str(tkey(t, "pstore"), r.pstore); pf_str(tkey(t, "pdocs"), r.pdocs);
    pf_u32(tkey(t, "seq"), r.seq); pf_u32(tkey(t, "reverts"), r.reverts); pf_u32(tkey(t, "deny"), r.deny); pf_u32(tkey(t, "tfp"), r.tfp);
    pf_str(tkey(t, "why"), r.why);
    pf_end();
}
static const PfRec PF_ALPHA_CONFIRMED = {1, "alpha", "mqtt://192.0.2.20:1883", "http://192.0.2.20:8420", "http://192.0.2.20:8420",
                                         "compiled", "mqtt://192.0.2.10:1883", "http://192.0.2.10:8420", "http://192.0.2.10:8420", 5, 0, 0, 0, ""};
static const PfRec PF_BETA_TRIAL = {2, "beta", "mqtt://192.0.2.30:1883", "http://192.0.2.30:8420", "http://192.0.2.30:8420",
                                    "alpha", "mqtt://192.0.2.20:1883", "http://192.0.2.20:8420", "http://192.0.2.20:8420", 7, 1, 0, 0, "timeout"};
static const PfRec PF_DELTA_CONFIRMED = {1, "delta", "mqtt://192.0.2.50:1883", "http://192.0.2.50:8420", "http://192.0.2.50:8420",
                                         "compiled", "mqtt://192.0.2.10:1883", "http://192.0.2.10:8420", "http://192.0.2.10:8420", 3, 0, 0, 0, ""};

static void case_records_written_by_preferences() {
    printf("-- a record written the way Arduino Preferences writes it is read as the same binding (Empty, Confirmed, Trial)\n");
    // Empty: no `state` key (the tier was never set, or was erased); the counters a revert leaves are there
    nvs_sim_reset(6);
    pf_begin(); pf_u32("bus.d.reverts", 2); pf_u32("bus.d.tfp", 77); pf_end();
    boot();
    check(bus_binding_active_source() == 1 && !bus_binding_active_is_trial(), "Empty (no state key, counters only): the compiled address");
    check(strcmp(bus_binding_active_mqtt(), "mqtt://192.0.2.10:1883") == 0, "Empty: the compiled broker");
    nvs_sim_reset(6);
    boot();
    check(bus_binding_active_source() == 1, "Empty (nothing at all): the compiled address");
    // Empty with counters, and a command: the tier is not populated, so a partial command merges onto the compiled floor, not onto
    // whatever the stale keys hold
    nvs_sim_reset(6);
    pf_begin(); pf_u32("bus.d.reverts", 2); pf_u32("bus.d.tfp", 77); pf_u8("bus.d.state", 0);
    pf_str("bus.d.name", "stale"); pf_str("bus.d.mqtt", "mqtt://192.0.2.77:1883"); pf_str("bus.d.store", "http://192.0.2.77:8420"); pf_end();
    boot();
    check(bus_binding_active_source() == 1, "Empty (state 0, stale addresses): the compiled address");
    command(NS_DEV, LINE_PARTIAL);
    check(said("trial") && !said("192.0.2.77"), "a partial command on that Empty tier is a trial on the compiled address, not on the stale one");
    check(tstr('d', "mqtt") == "mqtt://192.0.2.10:1883" && tstr('d', "store") == "http://192.0.2.99:8420", "its stored broker is the compiled one");
    // Confirmed, per-device
    nvs_sim_reset(6);
    pf_write_tier('d', PF_ALPHA_CONFIRMED);
    boot();
    check(bus_binding_active_source() == 2 && !bus_binding_active_is_trial(), "Confirmed per-device: source 2, no trial");
    check(strcmp(bus_binding_active_name(), "alpha") == 0 && strcmp(bus_binding_active_mqtt(), A_MQTT) == 0 &&
          strcmp(bus_binding_active_store(), A_STORE) == 0, "Confirmed per-device: the stored name, broker and store");
    check(!nvs_sim_timer_exists(), "Confirmed: no revert timer");
    // Confirmed, global only
    nvs_sim_reset(6);
    pf_write_tier('g', PF_DELTA_CONFIRMED);
    boot();
    check(bus_binding_active_source() == 3 && strcmp(bus_binding_active_name(), "delta") == 0, "Confirmed global (per-device Empty): source 3");
    // Trial: read as a trial, with its seq; it arms the timer; its confirm is stored over it in the same types; its revert goes back to `prev`
    nvs_sim_reset(6);
    pf_write_tier('d', PF_BETA_TRIAL);
    boot();
    check(bus_binding_active_source() == 2 && bus_binding_active_is_trial(), "Trial: source 2, a trial");
    check(strcmp(bus_binding_active_name(), "beta") == 0 && strcmp(bus_binding_active_mqtt(), B_MQTT) == 0, "Trial: the stored binding");
    check(bus_binding_trial_seq() == 7, "Trial: its seq");
    check(nvs_sim_timer_armed() && nvs_sim_timer_delay_us() == WINDOW_US, "Trial: the revert timer is armed for the window");
    bus_binding_note_store_vacuous("bus");
    echo();
    check(said_n("confirmed") == 1, "Trial: the proof confirms it");
    boot();
    check(bus_binding_active_source() == 2 && !bus_binding_active_is_trial() && strcmp(bus_binding_active_name(), "beta") == 0,
          "Trial confirmed: the next boot is beta, confirmed");
    // the same Trial, reverted: back to the `prev` the old code stored
    nvs_sim_reset(6);
    pf_write_tier('d', PF_BETA_TRIAL);
    boot();
    bus_binding_note_store_vacuous("bus");
    clear_answers();
    timer_fire();
    check(said_n("REVERTED from beta") == 1 && g_reboots == 1, "Trial: the window ends, reverted");
    boot();
    check(bus_binding_active_source() == 2 && !bus_binding_active_is_trial() && strcmp(bus_binding_active_name(), "alpha") == 0 &&
          strcmp(bus_binding_active_mqtt(), A_MQTT) == 0, "Trial reverted: the next boot is the `prev` of the old record, alpha");
    uint32_t rv = 0;
    check(nvs_sim_get_num(TIER_NS, "bus.d.reverts", &rv) && rv == 1, "the revert counted (the old record's tfp is not the trial's fingerprint, so the count starts at 1)");
}

// The types of the keys the glue writes are the ones Preferences reads and writes: u8 for `state`, u32 for the numbers, strings
// for the rest.  So a board can go back to the old controller firmware, and the old firmware's records read as above.
static void case_types_are_those_of_preferences() {
    printf("-- the keys the glue writes have the types Preferences uses (state u8, numbers u32, the rest strings)\n");
    fresh(0);
    command(NS_DEV, LINE_ALPHA);
    static const char* strs[] = {"name", "mqtt", "store", "docs", "pname", "pmqtt", "pstore", "pdocs", "why"};
    static const char* nums[] = {"seq", "reverts", "deny", "tfp"};
    bool ok = nvs_sim_type(TIER_NS, "bus.d.state") == 1;
    for (const char* k : strs) ok = ok && nvs_sim_type(TIER_NS, (std::string("bus.d.") + k).c_str()) == 3;
    for (const char* k : nums) ok = ok && nvs_sim_type(TIER_NS, (std::string("bus.d.") + k).c_str()) == 2;
    check(ok, "state is a u8, seq, reverts, deny and tfp are u32, the other nine are strings");
    check(nvs_sim_has(TIER_NS, "bus.d.state") && nvs_sim_has(TIER_NS, "bus.d.why"), "and every one of the fourteen keys is there");
}

// ---- NVS start-up ------------------------------------------------------------------------------------------------------
static void case_nvs_start_up_error() {
    printf("-- NVS start-up: what the glue does when nvs_flash_init() returns an error\n");
    // a stored binding, then a start in which NVS reports a version it does not know
    fresh(0);
    confirm_alpha();
    check(nvs_sim_has(TIER_NS, "bus.d.state"), "setup: a confirmed binding is stored");
    int erases = nvs_sim_erase_calls();
    nvs_sim_power_cycle();
    nvs_sim_init_error(ESP_ERR_NVS_NEW_VERSION_FOUND);
    bus_binding_reset();
    bus_binding_set_reboot(reboot_rec);
    bus_binding_boot_init(ID, 120);
    bus_binding_control_init(ID, publish_rec);
#ifdef BUS_BINDING_TEST_SEAM_ARDUINO
    // The Arduino core opens NVS (and erases it, on this error) before setup(); the glue never erases.
    check(nvs_sim_erase_calls() == erases, "Arduino setting: nothing is erased");
    check(nvs_sim_has(TIER_NS, "bus.d.state") && !nvs_sim_has(TIER_NS, "bus.d.nothing"), "Arduino setting: the stored binding is still there");
    check(bus_binding_active_source() == 1, "Arduino setting: with the store unusable the board runs on the compiled address");
    clear_answers();
    command(NS_DEV, LINE_BETA);
    check(said("not stored") && g_reboots == 0, "Arduino setting: a command is answered 'not stored' and does not restart");
    nvs_sim_init_error(ESP_OK);
    check(nvs_sim_erase_calls() == erases, "Arduino setting: still nothing erased once the error is gone");
#else
    // The display keeps its own rule: erase and start again.
    check(nvs_sim_erase_calls() == erases + 1, "display setting: the store is erased once and started again (as before)");
    check(!nvs_sim_has(TIER_NS, "bus.d.state"), "display setting: and the stored binding is gone with it");
#endif
    nvs_sim_init_error(ESP_OK);
    // NO_FREE_PAGES is treated the same way
    fresh(0);
    confirm_alpha();
    erases = nvs_sim_erase_calls();
    nvs_sim_power_cycle();
    nvs_sim_init_error(ESP_ERR_NVS_NO_FREE_PAGES);
    bus_binding_reset();
    bus_binding_set_reboot(reboot_rec);
    bus_binding_boot_init(ID, 120);
#ifdef BUS_BINDING_TEST_SEAM_ARDUINO
    check(nvs_sim_erase_calls() == erases, "Arduino setting: no erase on no free pages either");
#else
    check(nvs_sim_erase_calls() == erases + 1, "display setting: erase on no free pages (as before)");
#endif
    nvs_sim_init_error(ESP_OK);
}

#ifdef BUS_BINDING_TEST_SEAM_ARDUINO
// ---- the compiled floor of the controllers ---------------------------------------------------------------------------------
static void case_floor_of_the_controllers() {
    printf("-- the compiled floor: the host of the storage address plus the port, never MQTT_BROKER\n");
    fresh(0);
    check(bus_binding_active_source() == 1, "no stored binding: the compiled floor");
    check(strcmp(bus_binding_active_mqtt(), "mqtt://192.0.2.10:1883") == 0, "its broker is mqtt://<host of BUS_STORAGE_URL>:<MQTT_PORT>");
    check(strcmp(bus_binding_active_store(), "http://192.0.2.10:8420") == 0, "its store is BUS_STORAGE_URL");
    check(strcmp(bus_binding_active_name(), "compiled") == 0, "named compiled");
#ifdef MQTT_BROKER
    check(strstr(bus_binding_active_mqtt(), "decoy") == nullptr, "the demo shell's MQTT_BROKER (set to a decoy in this build) is not read");
#endif
}

// ---- the revert on the tick, and the timer's task as the fallback --------------------------------------------------------------
static const uint64_t GRACE_US = 90ULL * 1000000ULL;   // the timer's task takes the window itself if the tick has not within this
static uint32_t reverts_stored() { uint32_t v = 0; nvs_sim_get_num(TIER_NS, "bus.d.reverts", &v); return v; }
static void expect_back_on_alpha(const char* what) {
    boot();
    check(bus_binding_active_source() == 2 && !bus_binding_active_is_trial() && strcmp(bus_binding_active_name(), "alpha") == 0, what);
}

static void case_the_tick_takes_the_window() {
    printf("-- the window elapses: the timer's task only offers it; the tick takes it, answers, restarts\n");
    setup_trial(false);
    check(nvs_sim_timer_armed() && nvs_sim_timer_delay_us() == WINDOW_US, "setup: the timer is armed for the window");
    int sets = nvs_sim_stats().sets;
    nvs_sim_timer_fire();
    check(g_reboots == 0 && g_nstatus == 0 && nvs_sim_stats().sets == sets,
          "the timer's task at the window: no restart, no answer, nothing written (the publish is the loop task's)");
    check(nvs_sim_timer_armed() && nvs_sim_timer_delay_us() == GRACE_US, "it comes back after ninety seconds");
    bus_binding_tick(5000);
    check(said_n("REVERTED from beta") == 1 && g_reboots == 1, "the tick reverts: one answer, one restart");
    check(!nvs_sim_timer_armed(), "the timer is stopped");
    expect_back_on_alpha("the next boot is the binding before");
    check(reverts_stored() == 1, "counted once");
    // a stale call of the timer after that does nothing
    setup_trial(false);
    nvs_sim_timer_fire();
    bus_binding_tick(5000);
    clear_answers();
    nvs_sim_timer_force_arm();
    nvs_sim_timer_fire();
    nvs_sim_timer_force_arm();
    nvs_sim_timer_fire();
    bus_binding_tick(6000);
    bus_binding_tick(7000);
    check(g_reboots == 0 && !said("REVERTED"), "calls of the timer and ticks after the revert do nothing: no second revert, no second restart");
}

static void case_the_tick_comes_late_but_within_the_grace() {
    printf("-- the loop is blocked for 85 seconds after the window (a slow store), then ticks: the tick still takes it and says so\n");
    setup_trial(false);
    nvs_sim_clock_advance_us(WINDOW_US);   // the window elapses: the timer's task offers it and arms the grace
    check(g_reboots == 0 && nvs_sim_timer_armed() && nvs_sim_timer_delay_us() == GRACE_US, "setup: the window is offered, the grace runs");
    nvs_sim_clock_advance_us(85ULL * 1000000ULL);
    check(g_reboots == 0 && g_nstatus == 0 && nvs_sim_timer_armed(), "85 seconds on: the timer's task has not taken it");
    bus_binding_tick(5000);
    check(said_n("REVERTED from beta") == 1 && g_reboots == 1, "the tick comes: it reverts, says why, restarts, once");
    check(!nvs_sim_timer_armed(), "the timer is stopped");
    expect_back_on_alpha("the next boot is the binding before");
    check(reverts_stored() == 1, "counted once");
    // the clock running on past the grace after the tick: nothing more happens
    clear_answers();
    nvs_sim_clock_advance_us(60ULL * 1000000ULL);
    bus_binding_tick(6000);
    check(g_reboots == 0 && g_nstatus == 0, "no second revert after the grace would have ended");
    // and when the tick does not come within the grace, the timer's task still takes the window, without publishing
    setup_trial(false);
    nvs_sim_clock_advance_us(WINDOW_US);
    nvs_sim_clock_advance_us(GRACE_US - 1);
    check(g_reboots == 0, "one microsecond before the end of the grace: nothing yet");
    nvs_sim_clock_advance_us(1);
    check(g_reboots == 1 && g_nstatus == 0, "at the end of the grace: the timer's task restarts, publishing nothing");
    expect_back_on_alpha("the next boot is the binding before");
}

static void case_a_proven_trial_whose_confirm_was_not_stored_then_the_tick() {
    printf("-- the window is offered, both planes then hold but the confirm cannot be stored, then the tick: a proven trial is not reverted\n");
    setup_trial(false);
    nvs_sim_timer_fire();                 // the window is offered to the tick
    check(g_reboots == 0, "setup: offered, nothing taken");
    nvs_sim_fail_after_sets(0);
    echo();                               // both planes held; the confirm cannot be stored
    check(said("confirm not stored"), "setup: the confirm was not stored");
    nvs_sim_clear_faults();               // the store works again before the tick
    bus_binding_tick(5000);
    check(g_reboots == 0 && !said("REVERTED"), "the tick does not revert a proven trial: no restart, no answer of a revert");
    uint32_t v;
    check(!nvs_sim_get_num(TIER_NS, "bus.d.reverts", &v) || v == 0, "and none is counted");
}

static void case_the_tick_never_comes() {
    printf("-- loop() hangs: the tick never comes, and the timer's task stores the revert and restarts, saying nothing\n");
    setup_trial(false);
    nvs_sim_timer_fire();                 // the window
    check(g_reboots == 0, "setup: nothing yet after the window");
    nvs_sim_timer_fire();                 // ninety seconds later, the tick has not come
    check(g_reboots == 1, "the timer's task restarts after the grace");
    check(g_nstatus == 0, "and published nothing at all");
    uint32_t v;
    check(nvs_sim_get_num(TIER_NS, "bus.d.state", &v) && v == 1, "the store holds the confirmed record of the binding before");
    check(reverts_stored() == 1, "counted once");
    expect_back_on_alpha("the next boot is the binding before");
    // the flag stays taken over the restart: a command that comes in between the answer and the restart is refused, as on the tick's way
    setup_trial(false);
    nvs_sim_timer_fire();
    g_on_reboot = []() { command(NS_DEV, LINE_GAMMA); };
    nvs_sim_timer_fire();
    check(g_reboots == 1 && said("busy") && !said("trial (seq"), "a command at the restart is refused (busy), nothing is stored by it");
    expect_back_on_alpha("and the next boot is the binding before, not gamma");
    // the tick that comes after it (the loop was only slow): nothing
    setup_trial(false);
    nvs_sim_timer_fire();
    nvs_sim_timer_fire();
    check(g_reboots == 1, "setup: restarted");
    bus_binding_tick(9000);
    check(g_reboots == 1 && !said("REVERTED"), "a tick after that: no second revert, no answer");
}

static void case_events_between_the_window_and_the_tick() {
    printf("-- an echo, a store note or a command between the elapsed window and the tick\n");
    // the echo (the store plane vacuous): both planes hold, the tick finds a proven trial and does nothing
    setup_trial(false);
    nvs_sim_timer_fire();
    echo();
    check(said_n("confirmed") == 1 && g_reboots == 0, "the echo after the window confirms (the proof came first)");
    bus_binding_tick(5000);
    check(g_reboots == 0 && !said("REVERTED"), "and the tick that comes after it reverts nothing");
    boot();
    check(bus_binding_active_source() == 2 && !bus_binding_active_is_trial() && strcmp(bus_binding_active_name(), "beta") == 0, "the next boot is beta, confirmed");
    // the store plane is required (config:http): the store note alone is not a proof; the echo is still missing at the tick
    fresh(0);
    confirm_alpha();
    command(NS_DEV, LINE_BETA);
    boot();
    clear_answers();
    nvs_sim_timer_fire();
    bus_binding_note_store_ok();
    check(!said("confirmed"), "the store note after the window is not a proof by itself");
    bus_binding_tick(5000);
    check(said_n("REVERTED from beta") == 1 && g_reboots == 1, "the tick then reverts");
    check(said("no-echo") || said("echo"), "and says what was missing (the broker echo)");
    expect_back_on_alpha("the next boot is the binding before");
    // the store note and then the echo, both after the window and before the tick
    fresh(0);
    confirm_alpha();
    command(NS_DEV, LINE_BETA);
    boot();
    clear_answers();
    nvs_sim_timer_fire();
    bus_binding_note_store_ok();
    echo();
    bus_binding_tick(5000);
    check(said_n("confirmed") == 1 && g_reboots == 0 && !said("REVERTED"), "the store note and the echo before the tick confirm it, and the tick reverts nothing");
    // a command for the same tier: refused, the trial is open; and one for the other tier: cached
    setup_trial(false);
    nvs_sim_timer_fire();
    int sets = nvs_sim_stats().sets;
    command(NS_DEV, LINE_GAMMA);
    check(said("trial in progress") && nvs_sim_stats().sets == sets, "a command for the tier in trial is refused, nothing written");
    command(NS_ALL, LINE_DELTA);
    check(said("cached") && tstr('g', "name") == "delta", "a command for the other tier is cached");
    bus_binding_tick(5000);
    check(said_n("REVERTED from beta") == 1 && g_reboots == 1, "the tick then reverts the trial");
    boot();
    check(bus_binding_active_source() == 2 && strcmp(bus_binding_active_name(), "alpha") == 0 && tstr('g', "name") == "delta" &&
          read_tier('g').state == 1, "the next boot is alpha, and the cached global binding is still stored");
}

static void case_the_tick_and_the_timers_task_together() {
    printf("-- the tick and the timer's task at the same moment: one of them runs the revert, once\n");
    // 1. the tick runs it; the timer's task arrives, twice, while it answers and while it restarts
    setup_trial(false);
    nvs_sim_timer_fire();
    g_hooks.push_back([]() { nvs_sim_timer_force_arm(); nvs_sim_timer_fire(); nvs_sim_timer_fire(); });   // at the answer
    g_on_reboot = []() { nvs_sim_timer_force_arm(); nvs_sim_timer_fire(); nvs_sim_timer_fire(); };         // at the restart
    bus_binding_tick(5000);
    check(g_reboots == 1 && said_n("REVERTED from beta") == 1, "the tick ran it: one restart, one answer, whatever the timer's task did meanwhile");
    check(reverts_stored() == 1, "counted once");
    expect_back_on_alpha("and the next boot is the binding before");
    // 2. the timer's task runs it (the tick has not come); the tick arrives at its restart
    setup_trial(false);
    nvs_sim_timer_fire();
    g_on_reboot = []() { bus_binding_tick(6000); bus_binding_tick(6100); };
    nvs_sim_timer_fire();
    check(g_reboots == 1 && !said("REVERTED"), "the timer's task ran it: one restart, no answer, and the ticks that came during it did nothing");
    check(reverts_stored() == 1, "counted once");
    expect_back_on_alpha("and the next boot is the binding before");
    // 3. each takes the window only if the other has not: the window flag swaps once
    setup_trial(false);
    nvs_sim_timer_fire();                 // offered
    bus_binding_tick(5000);               // the tick takes it
    nvs_sim_timer_force_arm();
    nvs_sim_timer_fire();                 // a late call offers again; there is no trial left
    bus_binding_tick(5100);
    check(g_reboots == 1, "offered, taken by the tick, offered again late: one restart");
    // 4. the revert has to wait for a command that is storing (the flag is taken): it looks again, and does not give up
    setup_trial(false);
    g_hooks.push_back([]() { nvs_sim_timer_fire(); nvs_sim_timer_fire(); });   // the timer's task takes the window while the command answers
    command(NS_DEV, LINE_GAMMA);
    check(g_reboots == 0 && !said("REVERTED"), "a revert that finds a command storing waits");
    check(nvs_sim_timer_armed() && nvs_sim_timer_delay_us() == LOOK_AGAIN_US, "and looks again after a second");
    nvs_sim_timer_fire();
    bus_binding_tick(5000);
    check(g_reboots == 1 && said_n("REVERTED from beta") == 1, "and then reverts, on the tick");
}

static bool g_tick_way = true;
static void run_the_revert_one_way(bool tick_way) {
    nvs_sim_timer_fire();
    if (tick_way) bus_binding_tick(5000); else nvs_sim_timer_fire();
}
static void case_a_store_that_fails_at_each_put(bool tick_way) {
    printf("-- the revert's store fails at each put, %s\n", tick_way ? "the tick's way" : "the timer's task's way (no publishing)");
    g_tick_way = tick_way;
    int hits = 0;
    for (int n = 0; n < 40; n++) {
        setup_trial(false);
        nvs_sim_fail_after_sets(n);
        run_the_revert_one_way(tick_way);
        if (store_failures() == 0) break;
        hits++;
        char w[96];
        snprintf(w, sizeof(w), "put %d fails: no restart", n + 1);
        check(g_reboots == 0, w);
        snprintf(w, sizeof(w), "put %d fails: no 'reverted' answer", n + 1);
        check(!said("REVERTED"), w);
        if (tick_way) {
            snprintf(w, sizeof(w), "put %d fails: 'revert not stored' said once", n + 1);
            check(said_n("revert not stored") == 1, w);
        } else {
            snprintf(w, sizeof(w), "put %d fails: nothing published at all", n + 1);
            check(g_nstatus == 0, w);
        }
        snprintf(w, sizeof(w), "put %d fails: tried again after 30 seconds", n + 1);
        check(nvs_sim_timer_armed() && nvs_sim_timer_delay_us() == RETRY_US, w);
        // the retry works: on the same way
        nvs_sim_clear_faults();
        clear_answers();
        nvs_sim_timer_fire();
        if (tick_way) bus_binding_tick(6000); else nvs_sim_timer_fire();
        snprintf(w, sizeof(w), "put %d fails: the retry restarts once", n + 1);
        check(g_reboots == 1, w);
        snprintf(w, sizeof(w), "put %d fails: the retry says %s", n + 1, tick_way ? "reverted" : "nothing");
        check(tick_way ? said_n("REVERTED from beta") == 1 : !said("REVERTED"), w);
        snprintf(w, sizeof(w), "put %d fails: the revert counted once", n + 1);
        check(reverts_stored() == 1, w);
        expect_back_on_alpha("the retry's next boot is the binding before");
    }
    check(hits >= 8, "the revert has at least eight puts, and each was made to fail");
    // the commit fails
    setup_trial(false);
    nvs_sim_fail_commit(true);
    run_the_revert_one_way(tick_way);
    check(g_reboots == 0 && !said("REVERTED"), "the commit fails: no restart, no 'reverted'");
    check(tick_way ? said_n("revert not stored") == 1 : g_nstatus == 0, tick_way ? "the commit fails: 'revert not stored' said" : "the commit fails: nothing published");
    nvs_sim_fail_commit(false);
}
#endif

static void cases_one_by_one() {
    case_command_order_bookkeeping_and_seq();
    case_cached_branch_keeps_the_binding_before();
    case_the_buttons_erase_cut_after_each_key();
    case_the_buttons_erase_fails();
    case_adopt_with_room();
    case_store_full();
    case_store_nearly_full();
    case_write_fails_midway();
    case_each_write_fails();
    case_erase_fails();
    case_power_cut();
    case_commit_fails();
    case_change_fails_midway();
    case_cache_branch();
    case_busy_flag();
    case_flag_cleared_on_every_exit();
    case_scratch_is_cleared();
    case_confirm_writes_only_what_changes();
    case_confirm_store_fails(false);
    case_confirm_store_fails(true);
    case_confirm_commit_fails();
    case_confirm_is_tried_again();
    case_confirm_needs_no_erase();
    case_confirm_record_gone();
    case_revert_writes_only_what_changes();
    case_revert_store_fails(false);
    case_revert_store_fails(true);
    case_revert_commit_fails();
    case_revert_is_tried_again();
    case_revert_record_gone();
    case_confirm_and_revert_wait_for_a_command();
    case_a_late_revert_after_a_confirm_does_nothing();
    case_confirm_fails_at_the_first_write_or_past_the_last();
    case_marks();
    case_stack_depth();
    case_confirm_after_a_half_revert();
    case_confirm_that_fails_after_a_half_revert();
    case_no_revert_once_both_planes_held();
    case_a_proof_after_a_stored_revert();
    case_command_after_a_half_revert();
    case_a_command_cut_by_the_restart_of_a_revert();
    case_the_flag_at_each_end_of_a_revert_call();
    case_a_stated_limit_global_command_after_a_stopped_first_revert();
    case_first_trial_reverted();
    case_first_trial_revert_fails();
    case_empty_record_from_an_older_version();
    case_records_written_by_preferences();
    case_types_are_those_of_preferences();
    case_nvs_start_up_error();
#ifdef BUS_BINDING_TEST_SEAM_ARDUINO
    case_floor_of_the_controllers();
    case_the_tick_takes_the_window();
    case_the_tick_comes_late_but_within_the_grace();
    case_a_proven_trial_whose_confirm_was_not_stored_then_the_tick();
    case_the_tick_never_comes();
    case_events_between_the_window_and_the_tick();
    case_the_tick_and_the_timers_task_together();
    case_a_store_that_fails_at_each_put(true);
    case_a_store_that_fails_at_each_put(false);
#endif
}

// No argument: everything, one part after another.  The parts can also run at the same time, each in its own process:
//   program cases      the checks that are not generated
//   program orders     the orders of up to four events
//   program gaps N     the gap runs from start N (0 to 7)
//   program keep N     a command that stops half way keeps the old binding, branch N (0 to 2)
int main(int argc, char** argv) {
    std::string part = argc > 1 ? argv[1] : "all";
    int gs = argc > 2 ? atoi(argv[2]) : -1;
    bool all = part == "all";
    if (!all && part != "cases" && part != "orders" && part != "gaps" && part != "keep") { printf("unknown part %s\n", part.c_str()); return 2; }
    if (part == "gaps" && (gs < 0 || gs > 7)) { printf("gaps needs a start from 0 to 7\n"); return 2; }
    if (part == "keep" && (gs < 0 || gs > 2)) { printf("keep needs a branch from 0 to 2\n"); return 2; }
    if (all || part == "cases") cases_one_by_one();
    if (all) for (int b = 0; b < 3; b++) case_a_command_that_stops_keeps_the_old_binding(b);
    if (part == "keep") case_a_command_that_stops_keeps_the_old_binding(gs);
    if (all || part == "orders") case_every_order_of_events();
    if (all) for (int s = 0; s < 8; s++) case_gaps(s);
    if (part == "gaps") case_gaps(gs);
    printf("\n%d checks, %d failed\n", g_pass + g_fail, g_fail);
    return g_fail ? 1 : 0;
}
