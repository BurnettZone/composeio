// nvs_unchanged_host.cpp: host test (env native_nvs_unchanged): a command that changes nothing makes no flash write.
//
// The five stores a bus command makes: the binding (a cached binding on the other tier, and a repeated binding), its revert,
// the confirm of a trial, the config source and the transport.  Each is run twice with the same value (for the revert and the
// confirm: the store already holds the record the call would leave) and the second run must make NO nvs_set_* and NO
// nvs_erase_key (a selection also no nvs_commit).  bus_binding.cpp, bus_binding_core.cpp, config_source.cpp and bus_transport_select.cpp
// are compiled unchanged against the NVS stand-in (test/nvs_stubs/nvs_sim.cpp).  A green run says nothing about the real
// flash library or a board; the picture a flash write shifts is a board measure (see the spec node).
#include <cstdio>
#include <cstring>
#include <cstdlib>
#include <string>
#include <vector>
#include <cstdint>

#include "bus_binding.h"
#include "bus_binding_core.h"
#include "bus_transport.h"
#include "bus_can.h"
#include "bus_mqtt.h"
#include "bus_uart.h"
#include "config_source.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "nvs_sim.h"

int g_host_log_error_count = 0;
int g_host_log_warn_count = 0;

// The transports are not under test; bus_transport_select.cpp only names them in its registry.
class NullTransport final : public BusTransport {
public:
    const char* name() const override { return "null"; }
    bool needs_network() const override { return false; }
    bool start(const char*) override { return false; }
    void stop() override {}
    bool connected() const override { return false; }
    void subscribe(const char*) override {}
    void set_subscriptions(const char* const*, size_t) override {}
    bool poll(BusEvent*) override { return false; }
    size_t pending() const override { return 0; }
    int64_t pending_since_us() const override { return 0; }
    void publish_state(const char*, const char*) override {}
    void publish_number(const char*, double) override {}
    bool publish_raw(const char*, BusMessageType, const uint8_t*, size_t) override { return false; }
    size_t max_raw_value() const override { return 0; }
};
static NullTransport g_null;
BusTransport& bus_mqtt_transport() { return g_null; }
BusTransport& bus_uart_transport() { return g_null; }
BusTransport& bus_can_transport(void) { return g_null; }
bool bus_can_set_config(int32_t, int32_t, int32_t) { return false; }
bool bus_can_set_listen_only(bool) { return false; }
bool bus_uart_set_config(int32_t, int32_t, int32_t, int32_t) { return false; }

// config_source.cpp's scene copy uses blobs; no test here stores one, the stand-in has none
esp_err_t nvs_set_blob(nvs_handle_t, const char*, const void*, size_t) { return ESP_ERR_NVS_NOT_ENOUGH_SPACE; }
esp_err_t nvs_get_blob(nvs_handle_t, const char*, void*, size_t*) { return ESP_ERR_NVS_NOT_FOUND; }

static const char* ID = "test-board-1";
static const char* NS_DEV = "_device/test-board-1/bus";
static const char* NS_ALL = "_device/broadcast/bus";
static const char* TIER_NS = "composeio";
static const char* LINE_ALPHA = "bus=alpha mqtt=mqtt://192.0.2.20:1883 store=http://192.0.2.20:8420";
static const char* LINE_BETA = "bus=beta mqtt=mqtt://192.0.2.30:1883 store=http://192.0.2.30:8420";

static int g_reboots = 0;
static void reboot_rec(void) { g_reboots++; }
static std::string g_last_answer;
static void publish_rec(const char*, const char* msg) { g_last_answer = msg ? msg : ""; }
static int g_fail = 0, g_pass = 0;
static void check(bool ok, const char* what) {
    if (ok) g_pass++; else { g_fail++; printf("  FAIL: %s\n", what); }
}
static void boot() {
    nvs_sim_power_cycle();
    bus_binding_reset();
    bus_binding_set_reboot(reboot_rec);
    bus_binding_boot_init(ID, 120);
    bus_binding_control_init(ID, publish_rec);
}
static void fresh() {
    nvs_sim_reset(6);
    nvs_flash_init();
    g_reboots = 0;
    boot();
}
static bool command(const char* ns, const char* line) { return bus_binding_on_bus_value(ns, 2, 0, false, line); }
static void confirm_alpha() {
    command(NS_DEV, LINE_ALPHA);
    boot();
    bus_binding_note_store_vacuous("bus");
    bus_binding_note_echo(bus_binding_trial_seq());
    g_reboots = 0;
}
static void setup_trial() {
    fresh();
    confirm_alpha();
    command(NS_DEV, LINE_BETA);
    boot();
    bus_binding_note_store_vacuous("bus");
    g_reboots = 0;
}
// writes made since `before`: sets and erases (the library's commit writes no page; the binding store still asks for one, to
// see an earlier failed commit, the selections ask for none: see commits_since)
static int writes_since(const NvsSimStats& before) {
    NvsSimStats a = nvs_sim_stats();
    return (a.sets - before.sets) + (a.erases - before.erases);
}
static int commits_since(const NvsSimStats& before) { return nvs_sim_stats().commits - before.commits; }
struct Key { std::string k; int type; std::string v; };
// every key of the tier with its type: what a call left in the store
static std::vector<Key> snapshot() {
    std::vector<Key> out;
    std::string dump = nvs_sim_dump(TIER_NS);
    size_t pos = 0;
    while (pos < dump.size()) {
        size_t semi = dump.find(';', pos);
        std::string kv = dump.substr(pos, semi - pos);
        pos = semi + 1;
        size_t eq = kv.find('=');
        Key x;
        x.k = kv.substr(0, eq);
        x.v = kv.substr(eq + 1);
        x.type = nvs_sim_type(TIER_NS, x.k.c_str());
        out.push_back(x);
    }
    return out;
}
// put the store to a snapshot: what an earlier, identical call had left there
static void restore(const std::vector<Key>& snap) {
    nvs_handle_t h;
    nvs_open(TIER_NS, NVS_READWRITE, &h);
    for (auto& x : snap) {
        if (x.type == 1) nvs_set_u8(h, x.k.c_str(), (uint8_t)atoi(x.v.c_str()));
        else if (x.type == 2) nvs_set_u32(h, x.k.c_str(), (uint32_t)strtoul(x.v.c_str(), nullptr, 10));
        else if (x.type == 3) nvs_set_str(h, x.k.c_str(), x.v.c_str());
    }
    nvs_commit(h);
    nvs_close(h);
}

static void case_binding() {
    printf("-- the binding command: a repeated one writes nothing\n");
    fresh();
    confirm_alpha();
    NvsSimStats s = nvs_sim_stats();
    command(NS_DEV, LINE_ALPHA);
    check(writes_since(s) == 0, "binding, per-device tier: the same binding again: 0 NVS writes");
    check(g_reboots == 0, "binding, per-device tier: the same binding again: no restart (answered 'unchanged (no-op)')");

    command(NS_ALL, LINE_BETA);   // cached on the global tier while the per-device record is in force
    check(nvs_sim_has(TIER_NS, "bus.g.state"), "a first broadcast binding is cached (this one writes)");
    s = nvs_sim_stats();
    command(NS_ALL, LINE_BETA);
    check(writes_since(s) == 0, "binding, cached on the other tier: the same binding again: 0 NVS writes");
    check(g_reboots == 0, "binding, cached on the other tier: no restart");
    s = nvs_sim_stats();
    command(NS_ALL, LINE_ALPHA);
    check(writes_since(s) > 0, "a changed cached binding does write (the counter sees writes)");
}
// What a command wrote: the keys of the log since the last clear, as "set bus.g.pmqtt, set bus.g.state".  With D5_TRACE in the
// environment the test prints them (which keys a repeated command writes).
static std::string written_keys() {
    std::string out;
    for (size_t i = 0; i < nvs_sim_log_size(); i++) { if (i) out += ", "; out += nvs_sim_log_entry(i); }
    return out;
}
static std::string str_of(const char* key) {
    std::string v;
    return nvs_sim_get_str(TIER_NS, key, &v) ? v : std::string("<none>");
}
static uint32_t num_of(const char* key) {
    uint32_t v = 0xFFFFFFFFu;
    nvs_sim_get_num(TIER_NS, key, &v);
    return v;
}
static const char* MQ_ALPHA = "mqtt://192.0.2.20:1883";
static const char* MQ_BETA = "mqtt://192.0.2.30:1883";
static const char* LINE_BETA_AS_GAMMA = "bus=gamma mqtt=mqtt://192.0.2.30:1883 store=http://192.0.2.30:8420";
// the per-device tier holds alpha confirmed; the global tier holds alpha, then beta (cached, confirmed): prev = alpha, cur = beta
static void cached_beta_over_alpha() {
    fresh();
    confirm_alpha();
    command(NS_ALL, LINE_ALPHA);
    command(NS_ALL, LINE_BETA);
}
static void case_cached_repeat() {
    printf("-- the binding command cached on the other tier: a repeat of what the tier holds as Confirmed\n");
    cached_beta_over_alpha();
    check(num_of("bus.g.state") == 1 && str_of("bus.g.mqtt") == MQ_BETA && str_of("bus.g.pmqtt") == MQ_ALPHA,
          "the tier holds beta confirmed over alpha");
    std::string tier = nvs_sim_dump(TIER_NS);
    uint32_t seq = num_of("bus.g.seq");
    for (int n = 2; n <= 4; n++) {
        NvsSimStats s = nvs_sim_stats();
        nvs_sim_log_clear();
        g_last_answer.clear();
        command(NS_ALL, LINE_BETA);
        if (getenv("D5_TRACE")) printf("  command %d wrote: [%s]\n", n, written_keys().c_str());
        check(writes_since(s) == 0, "cached repeat: no set, no erase");
        check(nvs_sim_dump(TIER_NS) == tier, "cached repeat: the tier is as it was, key for key");
        check(str_of("bus.g.pmqtt") == MQ_ALPHA, "cached repeat: the previous binding is still the real previous one (alpha)");
        check(num_of("bus.g.seq") == seq, "cached repeat: seq unchanged");
        check(g_last_answer.find("cached") != std::string::npos && g_last_answer.find("beta") != std::string::npos,
              "cached repeat: the answer is still 'cached' with the name");
        check(g_reboots == 0, "cached repeat: no restart");
    }

    // the same addresses under another name: the name is stored, the previous binding is not touched
    nvs_sim_log_clear();
    command(NS_ALL, LINE_BETA_AS_GAMMA);
    check(str_of("bus.g.name") == "gamma", "same addresses, other name: the new name is stored");
    check(str_of("bus.g.pmqtt") == MQ_ALPHA && str_of("bus.g.mqtt") == MQ_BETA, "same addresses, other name: prev still alpha, cur still beta's address");
    check(num_of("bus.g.state") == 1, "same addresses, other name: still Confirmed");

    // the other tier holds the same binding as a Trial (the board ran the other tier at the boot): the command confirms it
    cached_beta_over_alpha();
    nvs_sim_put_u8(TIER_NS, "bus.g.state", 2);
    NvsSimStats s = nvs_sim_stats();
    command(NS_ALL, LINE_BETA);
    check(writes_since(s) > 0 && num_of("bus.g.state") == 1, "same binding held as Trial: the command writes and confirms it");
    check(str_of("bus.g.pmqtt") == MQ_ALPHA, "same binding held as Trial: the previous binding stays the one before that trial");

    // as Reverting
    cached_beta_over_alpha();
    nvs_sim_put_u8(TIER_NS, "bus.g.state", 3);
    s = nvs_sim_stats();
    command(NS_ALL, LINE_BETA);
    check(writes_since(s) > 0 && num_of("bus.g.state") == 1 && str_of("bus.g.mqtt") == MQ_BETA,
          "same binding held as Reverting: the command writes and ends Confirmed on it");

    // as Empty with old keys: it reads as no record
    cached_beta_over_alpha();
    nvs_sim_put_u8(TIER_NS, "bus.g.state", 0);
    s = nvs_sim_stats();
    command(NS_ALL, LINE_BETA);
    check(writes_since(s) > 0 && num_of("bus.g.state") == 1 && str_of("bus.g.mqtt") == MQ_BETA,
          "same binding's keys under state Empty: the command writes and ends Confirmed on it");

    // a repeat after a command that was cut half way finishes the job: the tier ends as after one whole command
    cached_beta_over_alpha();
    std::string whole = nvs_sim_dump(TIER_NS);
    int bad = 0, cuts = 0;
    for (int n = 0; n < 16; n++) {
        fresh();
        confirm_alpha();
        command(NS_ALL, LINE_ALPHA);
        nvs_sim_cut_after_sets(n);
        command(NS_ALL, LINE_BETA);
        boot();                                    // the power comes back
        command(NS_ALL, LINE_BETA);
        cuts++;
        if (nvs_sim_dump(TIER_NS) != whole) { bad++; if (getenv("D5_TRACE")) printf("  cut after %d sets: tier differs\n", n); }
    }
    check(bad == 0, "a repeat after a command cut after 0..15 sets ends as one whole command (16 cuts)");
    (void)cuts;
}
// ---- D6: a command that repeats the binding the tier holds must never make the tier read as an older binding ----
// what the GLOBAL tier reads as at the next start once the per-device tier is gone: name, mqtt address, and trial or not
static std::string next_global() {
    boot();
    nvs_sim_erase_key(TIER_NS, "bus.d.state");
    boot();
    return std::string(bus_binding_active_name()) + " " + bus_binding_active_mqtt() + (bus_binding_active_is_trial() ? " TRIAL" : "");
}
static bool reads_beta_address(const std::string& s) { return s.find(MQ_BETA) != std::string::npos && s.find("TRIAL") == std::string::npos; }
static void only_beta() { fresh(); confirm_alpha(); command(NS_ALL, LINE_BETA); }
static void stop_kind(int kind, int n) {
    if (kind == 0) nvs_sim_cut_after_sets(n);
    if (kind == 1) nvs_sim_fail_after_sets(n);
    if (kind == 2) nvs_sim_fail_one_set(n);
    if (kind == 3) nvs_sim_fail_commit(true);
    if (kind == 4) nvs_sim_cut_at_commit();
}
static const char* kind_name(int kind) {
    static const char* kn[] = {"power cut after sets", "every write fails from set", "one write fails at set", "the commit fails", "power cut at the commit"};
    return kn[kind];
}
static void case_rename_stopped() {
    printf("-- a rename (same addresses, other name) stopped at every write and at the commit keeps the tier's binding\n");
    for (int with_prev = 1; with_prev >= 0; with_prev--) {
        int bad = 0, runs = 0, bad_prev = 0;
        for (int kind = 0; kind < 5; kind++) for (int n = 0; n < 8; n++) {
            if (kind >= 3 && n) break;
            if (with_prev) cached_beta_over_alpha(); else only_beta();
            uint32_t seq = num_of("bus.g.seq");
            std::string pm = str_of("bus.g.pmqtt");
            g_last_answer.clear();
            stop_kind(kind, n);
            command(NS_ALL, LINE_BETA_AS_GAMMA);
            std::string answer = g_last_answer;
            nvs_sim_clear_faults();
            std::string next = next_global();
            runs++;
            bool ok = reads_beta_address(next) && num_of("bus.g.state") == 1;
            bool ok_prev = str_of("bus.g.pmqtt") == pm && num_of("bus.g.seq") == seq;
            if (!ok) { bad++; printf("  LOST: %s %d: next start reads [%s] state=%u answer[%s]\n", kind_name(kind), n, next.c_str(), num_of("bus.g.state"), answer.c_str()); }
            if (!ok_prev) bad_prev++;
        }
        check(runs == 26 && bad == 0, with_prev ? "rename stopped (26 stops), beta over alpha: the next start still reads beta's addresses"
                                                : "rename stopped (26 stops), no previous binding: the next start still reads beta's addresses (not the compiled one)");
        check(bad_prev == 0, with_prev ? "rename stopped, beta over alpha: prev and seq stay" : "rename stopped, no previous binding: prev and seq stay");
    }
    // the same, but the write that stops is the one of the name: the answer is 'not stored' and the tier still reads beta
    only_beta();
    nvs_sim_fail_commit(true);
    g_last_answer.clear();
    command(NS_ALL, LINE_BETA_AS_GAMMA);
    check(g_last_answer.find("not stored") != std::string::npos, "rename with a failed commit: answered 'not stored'");
    nvs_sim_clear_faults();
    // a rename never writes anything but the name
    cached_beta_over_alpha();
    nvs_sim_log_clear();
    command(NS_ALL, LINE_BETA_AS_GAMMA);
    check(written_keys() == "set bus.g.name", "a rename writes the name key alone");
}
static void case_repeat_of_prev_after_stop() {
    printf("-- the binding held in `prev`, commanded again after a command that was stopped\n");
    int bad = 0, healed = 0, reverting = 0;
    for (int n = 0; n < 16; n++) {
        fresh(); confirm_alpha(); command(NS_ALL, LINE_ALPHA);
        nvs_sim_cut_after_sets(n); command(NS_ALL, LINE_BETA); boot();
        bool was_reverting = num_of("bus.g.state") == 3;
        if (was_reverting) reverting++;
        for (int again = 0; again < 2; again++) command(NS_ALL, LINE_ALPHA);
        bool whole = num_of("bus.g.state") == 1 && str_of("bus.g.mqtt") == MQ_ALPHA && str_of("bus.g.pmqtt") == MQ_ALPHA;
        if (!was_reverting) continue;
        if (!whole) { bad++; printf("  cut %d: state=%u mqtt=%s after alpha again\n", n, num_of("bus.g.state"), str_of("bus.g.mqtt").c_str()); }
        else healed++;
    }
    check(reverting > 0, "some cut leaves the key `state` Reverting (the case exists)");
    check(bad == 0 && healed == reverting, "a record left Reverting is finished by the command for the binding it reads as (state Confirmed, whole)");
    // the same cut then the repeat of beta (the record's current keys are mixed, the tier reads as alpha): finished on beta
    int badb = 0;
    for (int n = 0; n < 16; n++) {
        fresh(); confirm_alpha(); command(NS_ALL, LINE_ALPHA);
        nvs_sim_cut_after_sets(n); command(NS_ALL, LINE_BETA); boot();
        command(NS_ALL, LINE_BETA);
        if (num_of("bus.g.state") != 1 || str_of("bus.g.mqtt") != MQ_BETA) badb++;
    }
    check(badb == 0, "beta again after a stopped beta command: the tier ends Confirmed on beta (16 cuts)");
}
static void case_repeat_asks_for_commit() {
    printf("-- a repeat still asks for the commit (it reports an earlier failure), and a failed one is not answered as stored\n");
    cached_beta_over_alpha();
    NvsSimStats s = nvs_sim_stats();
    command(NS_ALL, LINE_BETA);
    check(writes_since(s) == 0 && commits_since(s) == 1, "repeat: 0 sets, 0 erases, the commit asked for once");
    nvs_sim_fail_commit(true);
    g_last_answer.clear();
    s = nvs_sim_stats();
    command(NS_ALL, LINE_BETA);
    check(writes_since(s) == 0, "repeat with a failing commit: still 0 sets, 0 erases");
    check(g_last_answer.find("not stored") != std::string::npos && g_last_answer.find("cached") == std::string::npos,
          "repeat with a failing commit: answered 'not stored', not 'cached'");
    nvs_sim_clear_faults();
    // the reviewer's case: the commit failed and the put-back of `state` failed too, then the command again with the commit failing
    cached_beta_over_alpha();
    command(NS_ALL, LINE_ALPHA);
    nvs_sim_log_clear();
    command(NS_ALL, LINE_BETA);
    int k = (int)nvs_sim_log_size();
    cached_beta_over_alpha();
    command(NS_ALL, LINE_ALPHA);
    nvs_sim_fail_commit(true);
    nvs_sim_fail_one_set(k);
    command(NS_ALL, LINE_BETA);
    g_last_answer.clear();
    command(NS_ALL, LINE_BETA);
    check(g_last_answer.find("not stored") != std::string::npos, "beta again with the commit still failing: 'not stored'");
    nvs_sim_clear_faults();
}
static void case_damaged_by_main() {
    printf("-- a store already damaged by main's code (prev is a copy of cur)\n");
    cached_beta_over_alpha();
    nvs_handle_t h;
    nvs_open(TIER_NS, NVS_READWRITE, &h);
    nvs_set_str(h, "bus.g.pname", "beta");
    nvs_set_str(h, "bus.g.pmqtt", MQ_BETA);
    nvs_set_str(h, "bus.g.pstore", "http://192.0.2.30:8420");
    nvs_commit(h);
    nvs_close(h);
    std::string tier = nvs_sim_dump(TIER_NS);
    NvsSimStats s = nvs_sim_stats();
    command(NS_ALL, LINE_BETA);
    check(writes_since(s) == 0 && nvs_sim_dump(TIER_NS) == tier, "damaged store (prev = cur): a repeat writes nothing, the tier is as it was");
    command(NS_ALL, LINE_ALPHA);
    check(str_of("bus.g.pmqtt") == MQ_BETA && str_of("bus.g.mqtt") == MQ_ALPHA && num_of("bus.g.state") == 1,
          "damaged store: the next real change stores a right prev (beta) and ends Confirmed");
}
static void case_confirm() {
    printf("-- the trial's confirm: the store already holds the confirmed record\n");
    setup_trial();
    bus_binding_note_echo(bus_binding_trial_seq());
    std::vector<Key> left = snapshot();
    check(!left.empty(), "the first confirm stored a record");
    uint32_t st = 0;
    check(nvs_sim_get_num(TIER_NS, "bus.d.state", &st) && st == 1, "the first confirm made the state Confirmed");
    setup_trial();
    restore(left);
    NvsSimStats s = nvs_sim_stats();
    bus_binding_note_echo(bus_binding_trial_seq());
    check(writes_since(s) == 0, "confirm of a record the store already holds: 0 NVS writes");
    check(g_reboots == 0, "confirm: no restart");
}
static void case_revert() {
    printf("-- the trial's revert: the store already holds the reverted record\n");
    setup_trial();
    nvs_sim_timer_fire();
    check(g_reboots == 1, "the first revert restarts once");
    std::vector<Key> left = snapshot();
    uint32_t st = 0;
    check(nvs_sim_get_num(TIER_NS, "bus.d.state", &st) && st == 1, "the first revert made the state Confirmed (previous binding)");
    setup_trial();
    restore(left);
    NvsSimStats s = nvs_sim_stats();
    nvs_sim_timer_fire();
    check(writes_since(s) == 0, "revert of a record the store already holds: 0 NVS writes");
    check(g_reboots == 1, "revert: the restart still happens (the board runs the trial in RAM)");
}
static void case_config_source() {
    printf("-- config source selection\n");
    nvs_sim_reset(6);
    nvs_flash_init();
    check(config_source_set_selection("bus"), "first selection stored");
    check(nvs_sim_stats().sets >= 1, "(the first one wrote)");
    NvsSimStats s = nvs_sim_stats();
    check(config_source_set_selection("bus"), "same selection accepted");
    check(writes_since(s) == 0 && commits_since(s) == 0, "config_source: the same selection again: 0 NVS writes, 0 commits");
    s = nvs_sim_stats();
    check(config_source_set_selection("cached") && writes_since(s) > 0, "a changed selection writes");
    std::string v;
    check(nvs_sim_get_str(TIER_NS, "config", &v) && v == "cached", "and the stored value is the new one");
}
static void case_transport() {
    printf("-- transport selection\n");
    nvs_sim_reset(6);
    nvs_flash_init();
    check(bus_transport_set_selection("uart"), "first selection stored");
    NvsSimStats s = nvs_sim_stats();
    check(bus_transport_set_selection("uart"), "same selection accepted");
    check(writes_since(s) == 0 && commits_since(s) == 0, "transport: the same selection again: 0 NVS writes, 0 commits");
    s = nvs_sim_stats();
    check(bus_transport_set_selection("can") && writes_since(s) > 0, "a changed selection writes");
    std::string v;
    check(nvs_sim_get_str(TIER_NS, "transport", &v) && v == "can", "and the stored value is the new one");
}
int main() {
    case_binding();
    case_cached_repeat();
    case_rename_stopped();
    case_repeat_of_prev_after_stop();
    case_repeat_asks_for_commit();
    case_damaged_by_main();
    case_confirm();
    case_revert();
    case_config_source();
    case_transport();
    printf("\n%d checks, %d failed\n", g_pass + g_fail, g_fail);
    return g_fail ? 1 : 0;
}
