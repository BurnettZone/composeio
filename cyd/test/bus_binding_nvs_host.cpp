// bus_binding_nvs_host.cpp: host test of the bus binding command as the display runs it (env native_bus_binding_nvs).
//
// bus_binding.cpp and bus_binding_core.cpp are compiled unchanged, against a stand-in for the flash store
// (test/nvs_stubs/nvs_sim.cpp).  The core's decisions are tested by native_bus_binding; this tests what only the
// command path and the trial's own stores do: they write the store, ask for the restart, answer on the bus, take the
// one-at-a-time flag, and how deep the command goes on the stack.  Every check of a failed or cut store ends with a real
// next boot (the store is read by the code itself, after a power cycle of everything in RAM).  A green run says nothing
// about the real flash library, the real stack of the MQTT task, or a restart on a board.
//
// The run takes about 36 seconds (most of it the generated orders, 716,656 runs), on one macOS machine.
//   pio run -e native_bus_binding_nvs && .pio/build/native_bus_binding_nvs/program
// Must print "0 failed" and exit 0.
#include <cstdio>
#include <unistd.h>
#include <fcntl.h>
#include <cstring>
#include <functional>
#include <string>
#include <vector>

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
static void reboot_rec(void) {
    g_reboots++;
    if (g_on_reboot) {
        std::function<void()> h = g_on_reboot;
        g_on_reboot = nullptr;
        h();
    }
}
static void publish_rec(const char* ns, const char* v) {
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
    g_reboots = 0; g_nstatus = 0; g_hooks.clear(); g_on_reboot = nullptr; g_nested_handled = false;
    boot();
}
static void clear_answers() { g_nstatus = 0; g_reboots = 0; g_hooks.clear(); g_on_reboot = nullptr; }
static bool command(const char* ns, const char* line) { return bus_binding_on_bus_value(ns, 2, 0, false, line); }

// The state a tier's record would be read as, by the code itself: after a restart the active source is 1 (compiled
// address), 2 (stored per-device), 3 (stored global).
static void restart_and_report(unsigned* source, bool* trial) {
    boot();
    *source = bus_binding_active_source();
    *trial = bus_binding_active_is_trial();
}
// Take a trial through its confirmation, so the tier holds a confirmed record.
static void confirm_alpha() {
    command(NS_DEV, LINE_ALPHA);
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
    check(!nvs_sim_has(TIER_NS, "bus.d.state") || want_source_after != 1, "no state key is left for the tier");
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
    printf("-- the power goes while a stored binding is being changed\n");
    fresh(0);
    confirm_alpha();
    int before = nvs_sim_stats().sets;
    command(NS_DEV, LINE_BETA);
    int total = nvs_sim_stats().sets - before;
    check(total == 10, "setup: changing alpha to beta writes the ten keys that differ (four of prev, four of cur, seq, state)");
    for (int n = 0; n < total; n++) {
        fresh(0);
        confirm_alpha();
        nvs_sim_cut_after_sets(n);
        command(NS_DEV, LINE_BETA);
        unsigned src; bool trial;
        restart_and_report(&src, &trial);
        char what[100];
        snprintf(what, sizeof(what), "cut after %d writes: the tier reads as no record, not as a mix", n);
        check(src == 1 && !trial, what);
    }
}
static void case_erase_fails() {
    printf("-- the old state key cannot be erased\n");
    fresh(0);
    confirm_alpha();
    NvsSimStats before = nvs_sim_stats();
    nvs_sim_fail_erase(true);
    command(NS_DEV, LINE_BETA);
    check(nvs_sim_stats().sets == before.sets, "no key was written after the failed erase");
    check(g_reboots == 0, "no restart");
    check(said("not stored"), "the answer says it was not stored");
    nvs_sim_fail_erase(false);
    unsigned src; bool trial;
    restart_and_report(&src, &trial);
    check(src == 2 && !trial && strcmp(bus_binding_active_mqtt(), "mqtt://192.0.2.20:1883") == 0,
          "nothing was written: alpha is still the confirmed binding");
}
static void case_erase_fails_once() {
    printf("-- the first erase fails once, a second would work: a record nothing was written to is not dropped\n");
    fresh(0);
    confirm_alpha();
    NvsSimStats before = nvs_sim_stats();
    nvs_sim_fail_one_erase();
    command(NS_DEV, LINE_BETA);
    check(nvs_sim_stats().sets == before.sets, "no key was written after the failed erase");
    check(nvs_sim_stats().erases == before.erases, "no second erase was tried: nothing had been written");
    check(nvs_sim_has(TIER_NS, "bus.d.state"), "the state key of the stored binding is still there");
    check(g_reboots == 0 && said("not stored"), "no restart, answered not stored");
    unsigned src; bool trial;
    restart_and_report(&src, &trial);
    check(src == 2 && !trial && strcmp(bus_binding_active_mqtt(), A_MQTT) == 0, "alpha is still the confirmed binding");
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
    // A half-written record must not be read as a binding.  What the board falls back to is the compiled address.
    check(!(src == 2 && trial), "no trial with holes in it is read after the restart");
    check(src == 1, "the half-written tier reads as no record: the board is on the compiled address");
    check(strcmp(bus_binding_active_mqtt(), "mqtt://192.0.2.10:1883") == 0, "the broker address is the compiled one, not a mix");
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
static void setup_trial(bool history) {
    fresh(0);
    confirm_alpha();
    if (history) {
        for (int i = 0; i < 3; i++) {
            command(NS_DEV, LINE_GAMMA);      // armed: restart onto the trial
            boot();
            nvs_sim_timer_fire();             // the window ends: reverted
            boot();
        }
    }
    command(NS_DEV, LINE_BETA);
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
    nvs_sim_timer_fire();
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
    nvs_sim_timer_fire();
    check(said_n("REVERTED from beta") == 1 && g_reboots == 1, "answered reverted once, one restart");
    check(sets_logged() == "state name mqtt store docs reverts tfp why state ",
          "the state key says reverting first, then the four keys of the binding, the bookkeeping (deny did not change), the state key last");
    NextBoot b = next_boot();
    check(b.src == 2 && !b.trial && is_a(b) && !b.timer, "next boot: back on alpha, confirmed, no timer");
    setup_trial(true);
    nvs_sim_timer_fire();
    check(sets_logged() == "state name mqtt store docs reverts tfp why state ", "with history: the same keys (the counters of another target change, deny is the same)");
}
static void case_revert_store_fails(bool history) {
    printf("-- a revert whose store fails (history=%d): every write failing, or the power cut, at every step\n", (int)history);
    setup_trial(history);
    uint32_t reverts_before = 99;
    nvs_sim_get_num(TIER_NS, "bus.d.reverts", &reverts_before);
    nvs_sim_timer_fire();
    int total = (int)nvs_sim_log_size();
    check(total == 9, "setup: the number of writes of a clean revert");
    for (int mode = 0; mode < 2; mode++) {
        for (int n = 0; n < total; n++) {
            setup_trial(history);
            if (mode == 0) nvs_sim_fail_after_sets(n); else nvs_sim_cut_after_sets(n);
            nvs_sim_timer_fire();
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
                nvs_sim_timer_fire();
                nvs_sim_fail_after_sets(-1);
                clear_answers();
                nvs_sim_timer_fire();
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
        nvs_sim_timer_fire();
        expect_revert_not_stored("commit fails");
        check(stored_state() == 1, "every write reached the store: the state key is confirmed");
        nvs_sim_fail_commit(false);
        NextBoot b = next_boot();
        check(b.src == 2 && !b.trial && is_a(b) && !b.timer, "next boot: alpha, confirmed (the tier is not left)");

        // the power cut at the commit: every write is in, the commit is not
        setup_trial(history != 0);
        nvs_sim_cut_at_commit();
        nvs_sim_timer_fire();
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
        nvs_sim_timer_fire();
        std::string clean = nvs_sim_dump(TIER_NS);
        int total = (int)nvs_sim_log_size();
        for (int n = 0; n < total; n++) {
            setup_trial(history != 0);
            nvs_sim_fail_after_sets(n);
            nvs_sim_timer_fire();
            int starts = nvs_sim_timer_starts();
            nvs_sim_timer_fire();                       // the retry, still failing
            check(nvs_sim_timer_starts() == starts + 1 && nvs_sim_timer_armed(), "still failing: armed again");
            check(said_n("bus REFUSED: revert not stored (nvs)") == 1 && g_reboots == 0, "said once, still no restart");
            nvs_sim_fail_after_sets(-1);
            nvs_sim_timer_fire();                       // the retry that works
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
    nvs_sim_timer_fire();
    check(g_reboots == 1 && !said("not stored"), "restarted, not answered as a store failure");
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
    g_hooks.push_back([]() { nvs_sim_timer_fire(); });   // the window ends while the command answers
    sets = nvs_sim_stats().sets;
    command(NS_DEV, LINE_GAMMA);
    check(!said("REVERTED") && g_reboots == 0 && nvs_sim_stats().sets == sets, "the timer found the flag taken: no revert, no restart");
    check(nvs_sim_timer_armed() && nvs_sim_timer_delay_us() == LOOK_AGAIN_US, "it looks again after a second");
    nvs_sim_timer_fire();
    check(said_n("REVERTED from beta") == 1 && g_reboots == 1, "and then reverts");
}
static void case_a_late_revert_after_a_confirm_does_nothing() {
    printf("-- a revert timer that fires after the confirm (its call was already on the way) does nothing\n");
    setup_trial(false);
    echo();
    check(said_n("confirmed") == 1, "setup: confirmed");
    int sets = nvs_sim_stats().sets;
    nvs_sim_timer_force_arm();
    nvs_sim_timer_fire();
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
static void case_stack_depth() {
    printf("-- how deep the command goes on the stack, to its deepest store call\n");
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
            nvs_sim_timer_fire();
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
                nvs_sim_timer_fire();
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
    nvs_sim_timer_fire();
    check(!said("REVERTED") && g_reboots == 0 && !said("revert not stored"), "a late call: no revert, no answer, no restart");
    check(nvs_sim_timer_starts() == starts && !nvs_sim_timer_armed(), "and the timer is not started again");
    // a call that finds the flag taken must not start the timer again after the confirm has stopped it
    setup_trial(false);
    nvs_sim_fail_after_sets(0);
    echo();
    nvs_sim_fail_after_sets(-1);
    starts = nvs_sim_timer_starts();
    g_hooks.push_back([]() { nvs_sim_timer_force_arm(); nvs_sim_timer_fire(); });
    command(NS_DEV, LINE_GAMMA);                 // refused (a trial is open); the late call arrives while it answers
    check(!said("REVERTED") && g_reboots == 0 && nvs_sim_timer_starts() == starts && !nvs_sim_timer_armed(),
          "a call that finds the flag taken after the planes held: no revert, and no timer started again");
    echo();
    check(said_n("confirmed") == 1, "the next echo stores the confirm");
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
        nvs_sim_timer_fire();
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
            nvs_sim_timer_fire();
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
                nvs_sim_timer_fire();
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
//
// Rules:
//  1  an answer "confirmed X": the next boot is X whole, not a trial
//  2  an answer "REVERTED from X": the next boot is what the board ran on before X's trial was armed (as the store held it)
//  3  an answer "confirmed" or "REVERTED" after a store that failed during that event: never
//  4  a next boot is one whole binding, never a mix of two, and never an empty address (a trial too)
//  5  the board restarts only for a stored trial, a stored revert (the tier Empty when it had nothing before), or a record that is gone
//  6  after both planes held in this boot, a revert call does nothing: no answer, no restart, whatever the store did
// ---------------------------------------------------------------------------------------------------------------------
static const char* LINE_DELTA =
    "bus=delta mqtt=mqtt://192.0.2.50:1883 store=http://192.0.2.50:8420 docs=http://192.0.2.50:8420 confirm=120";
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

struct Gen {
    std::string start, order, fault;
    std::string before;            // store_view() just before the trial now running (or last armed) was armed
    std::string bf[2];             // per tier (d, g): the same, for the trial of that tier
    bool bfe[2] = {false, false};  // the tier held nothing then: a revert makes it Empty, and the board falls to the next tier
    char trial_tier = 'd';
    bool expect_trial = false;     // ... and that tier is itself a trial (the single-trial rule is per tier: a command on the other tier may have been taken)
    std::string expect_revert;     // what the next boot must be after a revert in the last event, worked out before it ran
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
};
static Gen G;
static int g_gen_runs = 0, g_gen_failed = 0;
static int g_rule_checked[7], g_rule_failed[7];
static std::vector<std::string> g_gen_failures;

static bool is_known(const std::string& t) { for (auto& k : G.known) if (k == t) return true; return false; }
static void learn(const std::string& t) { if (!is_known(t)) G.known.push_back(t); }
static void after_boot() { bus_binding_note_store_vacuous("bus"); G.proven = false; }

static void gen_boot() { boot(); after_boot(); }

static void apply_event(char e, int kind, int n) {
    G.ev = e; G.snapped = false; G.hit = false; G.why_not.clear();
    clear_answers();
    g_on_reboot = []() { G.snap_d = read_tier('d'); G.snap_g = read_tier('g'); G.snapped = true; };
    NvsSimStats b = nvs_sim_stats();
    std::string vb = store_view();
    G.was_trial = bus_binding_active_is_trial();
    G.proven_before = G.proven;
    if (kind == 1) nvs_sim_fail_after_sets(n);
    if (kind == 2) nvs_sim_cut_after_sets(n);
    if (kind == 3) nvs_sim_fail_commit(true);
    if (kind == 4) nvs_sim_cut_at_commit();
    G.target = (e == 'O') ? 'g' : 'd';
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
    else if (e == 'W') nvs_sim_timer_fire();
    else if (e == 'L') { if (nvs_sim_timer_exists()) { nvs_sim_timer_force_arm(); nvs_sim_timer_fire(); } }
    else if (e == 'C') { echo(); if (G.was_trial) G.proven = true; }
    else if (e == 'N') bus_binding_note_reason("store-http-404");
    NvsSimStats a = nvs_sim_stats();
    G.hit = (a.failed_sets + a.failed_erases + a.failed_commits) > (b.failed_sets + b.failed_erases + b.failed_commits);
    G.reboots = g_reboots;
    G.answers.clear();
    for (int i = 0; i < g_nstatus; i++) G.answers += g_status[i] + " ; ";
    bool cut = (kind == 2 || kind == 4) && G.hit;
    nvs_sim_clear_faults();
    // what a command stored is a whole binding from now on
    if (said("trial (seq") || said("cached")) {
        TSnap t = read_tier(G.target);
        if (t.state > 0) learn(tup_of(t));
    }
    if (said("trial (seq")) {
        int ti = G.target == 'g';
        G.bf[ti] = vb;
        G.bfe[ti] = vb.compare(0, 2, G.target == 'd' ? "2:" : "3:") != 0;
    }
    if ((cut || G.hit) && (e == 'S' || e == 'O' || e == 'P')) {
        // a command that was cut or whose store failed: what it left is whole (the `state` key is written last) or not a record;
        // a stored trial is a whole binding of the command, answered or not
        TSnap t = read_tier(G.target);
        if (t.state > 0) learn(tup_of(t));
        if (t.state == 2) { int ti = G.target == 'g'; G.bf[ti] = vb; G.bfe[ti] = vb.compare(0, 2, G.target == 'd' ? "2:" : "3:") != 0; }
    }
    if (G.reboots > 0 || cut) gen_boot();
}

static void gen_fail(int rule, const char* msg) {
    g_rule_failed[rule]++;
    g_gen_failed++;
    if (g_gen_failures.size() < 14)
        g_gen_failures.push_back(std::string("rule ") + std::to_string(rule) + " " + msg + " | start " + G.start + " order " + G.order +
                                 " fault " + G.fault + " | said: " + G.answers);
}
static void gen_check_rules() {
    std::string said_all = G.answers;
    NextBoot nb = next_boot();
    std::string view = boot_view();
    char t = G.target;
    // rule 1
    size_t pc = said_all.find(" confirmed");
    if (said_all.find("bus=") != std::string::npos && pc != std::string::npos) {
        g_rule_checked[1]++;
        size_t b = said_all.rfind("bus=", pc);
        std::string x = said_all.substr(b + 4, pc - b - 4);
        if (nb.trial || nb.name != x || !is_known(view.substr(2))) gen_fail(1, ("confirmed " + x + " but the next boot is " + view + (nb.trial ? " (a trial)" : "")).c_str());
    }
    // rule 2
    if (said_all.find("REVERTED from") != std::string::npos) {
        g_rule_checked[2]++;
        if ((nb.trial && !G.expect_trial) || view != G.expect_revert) gen_fail(2, ("reverted but the next boot is " + view + (nb.trial ? " (a trial)" : "") + " and it should be " + G.expect_revert).c_str());
    }
    // rule 3
    if (G.hit && (said_all.find(" confirmed") != std::string::npos || said_all.find("REVERTED") != std::string::npos)) {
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
        if (G.snapped) {
            TSnap tier = (G.ev == 'S' || G.ev == 'P') ? G.snap_d : G.ev == 'O' ? G.snap_g : TSnap();
            if (G.ev == 'S' || G.ev == 'P' || G.ev == 'O') {
                ok = said_all.find("trial (seq") != std::string::npos && tier.state == 2 && !tier.mqtt.empty() && !tier.store.empty();
            } else {
                // a revert: the tier the board ran on
                TSnap& s = G.before.compare(0, 2, "3:") == 0 || nb.src == 3 ? G.snap_g : G.snap_d;
                (void)s;
                bool stored_revert = false, gone = false;
                for (int i = 0; i < 2; i++) {
                    TSnap& q = i ? G.snap_g : G.snap_d;
                    if (q.state == 1 && tup(q.name, q.mqtt, q.store, q.docs) == tup(q.pname, q.pmqtt, q.pstore, q.pdocs)) stored_revert = true;
                    if (q.state == 0) stored_revert = true;   // a revert to nothing: the tier is Empty
                    if (q.state == -1) gone = true;
                }
                ok = (stored_revert || gone) && said_all.find("REVERTED") != std::string::npos ? true : (gone && said_all.find("REVERTED") == std::string::npos);
            }
        }
        if (!ok) gen_fail(5, "a restart that is not for a stored trial, a stored revert or a record that is gone");
    }
    // rule 6
    if (G.proven_before && (G.ev == 'W' || G.ev == 'L')) {
        g_rule_checked[6]++;
        if (G.reboots > 0 || said_all.find("REVERTED") != std::string::npos) gen_fail(6, "a revert after both planes held");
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
    if (s == 2 || s == 7) { command(NS_ALL, LINE_ALPHA); boot(); after_boot(); echo(); }
    if (s == 1) { command(NS_DEV, LINE_ALPHA); boot(); after_boot(); echo(); }
    if (s == 7) { G.bf[1] = store_view(); command(NS_ALL, LINE_BETA); boot(); after_boot(); }
    if (s == 3) { G.bf[0] = store_view(); G.bfe[0] = true; command(NS_DEV, LINE_ALPHA); boot(); after_boot(); }
    if (s == 4) { G.bf[1] = store_view(); G.bfe[1] = true; command(NS_ALL, LINE_ALPHA); boot(); after_boot(); }
    clear_answers();
    if (s == 1) G.bf[0] = store_view();
    if (s == 2) G.bf[1] = store_view();
}

static void run_order(int s, const std::string& order, int pos, int kind, int n, bool* hit) {
    gen_start(s);
    char fb[40];
    snprintf(fb, sizeof(fb), kind == 0 ? "none" : kind == 1 ? "fail@%d(%d)" : kind == 2 ? "cut@%d(%d)" : kind == 3 ? "commit-fail@%d" : "commit-cut@%d", kind == 1 || kind == 2 ? n : pos, pos);
    G.order = order; G.fault = fb;
    for (int i = 0; i < (int)order.size(); i++) {
        bool last = i + 1 == (int)order.size();
        apply_event(order[i], i == pos ? kind : 0, n);
        if (i == pos && hit) *hit = G.hit;
        if (last) gen_check_rules();
    }
    g_gen_runs++;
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
    static const char* rn[] = {"", "an answer confirmed X means the next boot is X, not a trial",
        "an answer reverted means the next boot is the binding before", "no confirmed or reverted answer after a failed store",
        "a next boot is one whole binding, with addresses (a trial too)", "a restart only for a stored trial, a stored revert, or a record that is gone",
        "after both planes held, a revert call does nothing"};
    for (int r = 1; r <= 6; r++) {
        printf("   rule %d: %d runs checked, %d failed\n", r, g_rule_checked[r], g_rule_failed[r]);
        check(g_rule_failed[r] == 0 && g_rule_checked[r] > 0, rn[r]);
    }
}

int main() {
    case_adopt_with_room();
    case_store_full();
    case_store_nearly_full();
    case_write_fails_midway();
    case_each_write_fails();
    case_erase_fails();
    case_erase_fails_once();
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
    case_first_trial_reverted();
    case_first_trial_revert_fails();
    case_empty_record_from_an_older_version();
    case_every_order_of_events();
    printf("\n%d checks, %d failed\n", g_pass + g_fail, g_fail);
    return g_fail ? 1 : 0;
}
