// bus_binding_nvs_host.cpp: host test of the bus binding command as the display runs it (env native_bus_binding_nvs).
//
// bus_binding.cpp and bus_binding_core.cpp are compiled unchanged, against a stand-in for the flash store
// (test/nvs_stubs/nvs_sim.cpp).  The core's decisions are tested by native_bus_binding; this tests what only the
// command path does: it writes the store, asks for the restart, answers on the bus, takes the one-at-a-time flag, and
// how deep it goes on the stack.  A green run says nothing about the real flash library, the real stack of the MQTT
// task, or a restart on a board.
//
//   pio run -e native_bus_binding_nvs && .pio/build/native_bus_binding_nvs/program
// Must print "0 failed" and exit 0.
#include <cstdio>
#include <cstring>
#include <string>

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
static const char* LINE_PARTIAL = "bus=gamma store=http://192.0.2.99:8420";

static int g_reboots = 0;
static std::string g_status[32];
static int g_nstatus = 0;
static const char* g_nested_line = nullptr;   // when set, the next answer published starts a second command
static bool g_nested_handled = false;

static void reboot_rec(void) { g_reboots++; }
static void publish_rec(const char* ns, const char* v) {
    if (g_nstatus < 32) g_status[g_nstatus++] = std::string(ns) + " = " + v;
    if (g_nested_line) {
        const char* line = g_nested_line;
        g_nested_line = nullptr;
        g_nested_handled = bus_binding_on_bus_value(NS_DEV, 2, 0, false, line);
    }
}
static bool said(const char* needle) {
    for (int i = 0; i < g_nstatus; i++)
        if (g_status[i].find(needle) != std::string::npos) return true;
    return false;
}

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
    g_reboots = 0; g_nstatus = 0; g_nested_line = nullptr; g_nested_handled = false;
    boot();
}
static void clear_answers() { g_nstatus = 0; g_reboots = 0; }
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
    for (int n = 0; n < 14; n++) {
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
    printf("-- one command at a time\n");
    fresh(0);
    g_nested_line = LINE_BETA;       // a second command arrives while the first is answering
    command(NS_DEV, LINE_ALPHA);
    check(g_nested_handled, "the second command is taken as a binding command");
    check(said("busy"), "the second command is answered busy");
    unsigned src; bool trial;
    restart_and_report(&src, &trial);
    check(src == 2 && trial && strcmp(bus_binding_active_mqtt(), "mqtt://192.0.2.20:1883") == 0,
          "the first command completed intact (alpha), not mixed with the second");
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

int main() {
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
    case_stack_depth();
    printf("\n%d checks, %d failed\n", g_pass + g_fail, g_fail);
    return g_fail ? 1 : 0;
}
