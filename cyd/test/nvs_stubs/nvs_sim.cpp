// nvs_sim.cpp: HOST STAND-IN for the chip's NVS, as far as the binding code can tell.  NOT the real library.
//
// Modelled (from the ESP-IDF documentation and nvs.h):
//  - namespaces: a read-only open of a namespace that does not exist -> ESP_ERR_NVS_NOT_FOUND; a read-write open makes it.
//  - open mode: a set, erase or commit on a read-only handle -> ESP_ERR_NVS_READ_ONLY.
//  - names: key and namespace at most 15 characters and not empty.
//  - types: a get of the wrong type -> ESP_ERR_NVS_TYPE_MISMATCH; get_str into a too small buffer -> INVALID_LENGTH.
//  - strings at most 4000 bytes with the NUL.
//  - writes go to flash at once, in nvs_set_*(), not in nvs_commit(): that is what the library does, and it is why a
//    store that runs out of room half way leaves the keys it did write.  nvs_commit() only counts.
//  - capacity: `pages` pages of 126 entries; one page is kept free for garbage collection.  A number takes 1 entry, a
//    string or blob 1 + ceil(len/32), a namespace 1.  A new value needs room while the old one is still there.
//    Out of room -> ESP_ERR_NVS_NOT_ENOUGH_SPACE.
// Not modelled: page fragmentation (a string cannot straddle pages, so the real library can refuse with entries still
// free), wear, blob chunking, flash errors other than the ones the test injects, CRC, and the stack the real library
// and the flash driver use.
#include "nvs.h"
#include "nvs_flash.h"
#include "nvs_sim.h"
#include "esp_timer.h"
#include <cstring>
#include <map>
#include <vector>
#include <cstdint>
#include <string>

struct SimTimer {
    void (*cb)(void*) = nullptr;
    void* arg = nullptr;
    bool exists = false, armed = false;
    uint64_t delay_us = 0, deadline_us = 0;
    int starts = 0, stops = 0;
};
static SimTimer g_timer;
static uint64_t g_clock_us = 0;   // the simulated clock: moved only by nvs_sim_clock_advance_us

namespace {
struct Val { int type; uint32_t num; std::string str; size_t entries; };   // type 1=u8 2=u32 3=str 4=blob
struct Hnd { std::string ns; bool rw; bool open; };
std::map<std::string, Val> g_vals;          // key "namespace\x01key"
std::map<std::string, int> g_ns;
std::vector<Hnd> g_h;
int g_pages = 6;
bool g_init = false;
int g_fail_after = -1;
int g_cut_after = -1;      // power cut: after this many sets every write, erase and commit fails until the next power cycle
bool g_dead = false;
bool g_fail_commit = false, g_fail_erase = false;
int g_fail_one = -1;       // only the set with this many sets before it fails
bool g_fail_erase_once = false;
bool g_cut_at_commit = false;
int g_cut_after_erases = -1;   // power cut: after this many nvs_erase_key calls every write, erase and commit fails until the next power cycle
int g_hatch_polls = 0;         // the escape-hatch button reads pressed for this many polls
uint64_t g_delay_us = 0;       // time that vTaskDelay has passed (the hatch measures its hold with it)
int g_erase_fail_at = -1, g_erase_fail_kind = 0;   // the (at+1)th nvs_erase_key from now fails: kind 1 and every one after it, 2 only it, 3 only it and then its page is dead
int g_dead_page = -1, g_page_mod = 2, g_page_salt = 0;   // a dead page: its keys can be read but not changed (set, erase) until the next power cycle
int g_open_fail_at = -1;       // the (at+1)th read-write nvs_open from now fails
int g_commit_fail_at = -1;     // the (at+1)th nvs_commit from now fails, and every one after it
int g_failed_opens = 0;
std::vector<std::string> g_log;
NvsSimStats g_stats;
const char* g_base = nullptr;
size_t g_depth = 0;

// Built at the top of each nvs_* call that the code under test makes (not in this file's helpers, whose frames the real
// library does not have): how far below the mark the call's frame is (stacks grow down).
struct Probe {
    Probe() {
        const char* f = (const char*)__builtin_frame_address(0);
        if (g_base && g_base > f && (size_t)(g_base - f) > g_depth) g_depth = (size_t)(g_base - f);
    }
};

size_t span(int type, size_t len) { return (type == 3 || type == 4) ? 1 + (len + 31) / 32 : 1; }
size_t used() {
    size_t u = g_ns.size();
    for (auto& kv : g_vals) u += kv.second.entries;
    return u;
}
size_t capacity() { return (size_t)(g_pages - 1) * 126; }
std::string mk(const std::string& ns, const char* key) { return ns + "\x01" + key; }
bool bad_name(const char* s) { return !s || !s[0]; }
int page_of(const char* key) { int h = g_page_salt; for (const char* c = key; *c; c++) h += (unsigned char)*c; return h % g_page_mod; }
esp_err_t check_set(nvs_handle_t h, const char* key, Hnd** out) {
    if (h == 0 || h > g_h.size() || !g_h[h - 1].open) return ESP_ERR_NVS_INVALID_HANDLE;
    *out = &g_h[h - 1];
    if (!(*out)->rw) return ESP_ERR_NVS_READ_ONLY;
    if (bad_name(key)) return ESP_ERR_NVS_INVALID_NAME;
    if (strlen(key) > 15) return ESP_ERR_NVS_KEY_TOO_LONG;
    return ESP_OK;
}
esp_err_t put(nvs_handle_t h, const char* key, Val v) {
    Hnd* hd;
    esp_err_t e = check_set(h, key, &hd);
    if (e != ESP_OK) { g_stats.failed_sets++; return e; }
    if (g_dead) { g_stats.failed_sets++; return ESP_FAIL; }
    if (g_dead_page >= 0 && page_of(key) == g_dead_page) { g_stats.failed_sets++; return ESP_FAIL; }
    if (g_cut_after == 0) { g_dead = true; g_stats.failed_sets++; return ESP_FAIL; }
    if (g_cut_after > 0) g_cut_after--;
    if (g_fail_after == 0) { g_stats.failed_sets++; return ESP_ERR_NVS_NOT_ENOUGH_SPACE; }
    if (g_fail_after > 0) g_fail_after--;
    if (g_fail_one == 0) { g_fail_one = -1; g_stats.failed_sets++; return ESP_ERR_NVS_NOT_ENOUGH_SPACE; }
    if (g_fail_one > 0) g_fail_one--;
    if (used() + v.entries > capacity()) { g_stats.failed_sets++; return ESP_ERR_NVS_NOT_ENOUGH_SPACE; }
    g_vals[mk(hd->ns, key)] = v;
    g_log.push_back(std::string("set ") + key);
    g_stats.sets++;
    return ESP_OK;
}
esp_err_t get(nvs_handle_t h, const char* key, int type, Val** out) {
    if (h == 0 || h > g_h.size() || !g_h[h - 1].open) return ESP_ERR_NVS_INVALID_HANDLE;
    if (bad_name(key)) return ESP_ERR_NVS_INVALID_NAME;
    if (strlen(key) > 15) return ESP_ERR_NVS_KEY_TOO_LONG;
    auto it = g_vals.find(mk(g_h[h - 1].ns, key));
    if (it == g_vals.end()) return ESP_ERR_NVS_NOT_FOUND;
    if (it->second.type != type) return ESP_ERR_NVS_TYPE_MISMATCH;
    *out = &it->second;
    return ESP_OK;
}
}  // namespace

// A start-up fault: nvs_flash_init() returns this error until an erase (what the real erase and re-init cure) or until cleared.
esp_err_t g_init_err = ESP_OK;
int g_erase_calls = 0;
esp_err_t nvs_flash_init(void) { if (g_init_err != ESP_OK) return g_init_err; g_init = true; return ESP_OK; }
esp_err_t nvs_flash_erase(void) { g_erase_calls++; g_vals.clear(); g_ns.clear(); g_init_err = ESP_OK; return ESP_OK; }
void nvs_sim_init_error(esp_err_t e) { g_init_err = e; }
int nvs_sim_erase_calls(void) { return g_erase_calls; }
int nvs_sim_type(const char* ns, const char* key) { auto it = g_vals.find(mk(ns, key)); return it == g_vals.end() ? 0 : it->second.type; }

esp_err_t nvs_open(const char* ns, nvs_open_mode_t mode, nvs_handle_t* h) {
    Probe probe;
    if (!g_init) return ESP_ERR_NVS_NOT_INITIALIZED;
    if (mode == NVS_READWRITE) {
        if (g_open_fail_at == 0) { g_failed_opens++; return ESP_FAIL; }
        if (g_open_fail_at > 0) g_open_fail_at--;
    }
    if (bad_name(ns) || strlen(ns) > 15) return ESP_ERR_NVS_INVALID_NAME;
    if (!g_ns.count(ns)) {
        if (mode == NVS_READONLY) return ESP_ERR_NVS_NOT_FOUND;
        if (used() + 1 > capacity()) return ESP_ERR_NVS_NOT_ENOUGH_SPACE;
        g_ns[ns] = 1;
    }
    g_h.push_back({ns, mode == NVS_READWRITE, true});
    *h = (nvs_handle_t)g_h.size();
    return ESP_OK;
}
void nvs_close(nvs_handle_t h) { if (h && h <= g_h.size()) g_h[h - 1].open = false; }
esp_err_t nvs_commit(nvs_handle_t h) {
    Probe probe;
    if (h == 0 || h > g_h.size() || !g_h[h - 1].open) return ESP_ERR_NVS_INVALID_HANDLE;
    if (!g_h[h - 1].rw) return ESP_ERR_NVS_READ_ONLY;
    if (g_commit_fail_at == 0) { g_stats.failed_commits++; return ESP_FAIL; }
    if (g_commit_fail_at > 0) g_commit_fail_at--;
    if (g_cut_at_commit) { g_cut_at_commit = false; g_dead = true; }
    if (g_fail_commit || g_dead) { g_stats.failed_commits++; return ESP_FAIL; }
    g_stats.commits++;
    return ESP_OK;
}
esp_err_t nvs_set_u8(nvs_handle_t h, const char* k, uint8_t v) { Probe probe; return put(h, k, {1, v, "", span(1, 0)}); }
esp_err_t nvs_set_u32(nvs_handle_t h, const char* k, uint32_t v) { Probe probe; return put(h, k, {2, v, "", span(2, 0)}); }
esp_err_t nvs_set_str(nvs_handle_t h, const char* k, const char* v) {
    Probe probe;
    if (!v) return ESP_ERR_NVS_INVALID_NAME;
    if (strlen(v) + 1 > 4000) return ESP_ERR_NVS_VALUE_TOO_LONG;
    return put(h, k, {3, 0, v, span(3, strlen(v) + 1)});
}
esp_err_t nvs_get_u8(nvs_handle_t h, const char* k, uint8_t* v) { Probe probe; Val* x; esp_err_t e = get(h, k, 1, &x); if (e == ESP_OK) *v = (uint8_t)x->num; return e; }
esp_err_t nvs_get_u32(nvs_handle_t h, const char* k, uint32_t* v) { Probe probe; Val* x; esp_err_t e = get(h, k, 2, &x); if (e == ESP_OK) *v = x->num; return e; }
esp_err_t nvs_get_str(nvs_handle_t h, const char* k, char* out, size_t* len) {
    Probe probe;
    Val* x; esp_err_t e = get(h, k, 3, &x);
    if (e != ESP_OK) return e;
    size_t need = x->str.size() + 1;
    if (!out) { *len = need; return ESP_OK; }
    if (*len < need) { *len = need; return ESP_ERR_NVS_INVALID_LENGTH; }
    memcpy(out, x->str.c_str(), need); *len = need;
    return ESP_OK;
}
esp_err_t nvs_erase_key(nvs_handle_t h, const char* k) {
    Probe probe;
    Hnd* hd; esp_err_t e = check_set(h, k, &hd);
    if (e != ESP_OK) return e;
    if (g_cut_after_erases == 0) g_dead = true;
    if (g_cut_after_erases > 0) g_cut_after_erases--;
    if (g_dead_page >= 0 && page_of(k) == g_dead_page) { g_stats.failed_erases++; return ESP_FAIL; }
    if (g_erase_fail_at == 0 && g_erase_fail_kind == 1) { g_stats.failed_erases++; return ESP_FAIL; }
    if (g_erase_fail_at == 0) { g_erase_fail_at = -1; if (g_erase_fail_kind == 3) g_dead_page = page_of(k); g_stats.failed_erases++; return ESP_FAIL; }
    if (g_erase_fail_at > 0) g_erase_fail_at--;
    if (g_fail_erase || g_fail_erase_once || g_dead) { g_fail_erase_once = false; g_stats.failed_erases++; return ESP_FAIL; }
    g_stats.erases++;
    if (!g_vals.erase(mk(hd->ns, k))) return ESP_ERR_NVS_NOT_FOUND;
    g_log.push_back(std::string("erase ") + k);
    return ESP_OK;
}

// ---- test control ----
void nvs_sim_reset(int pages) {
    g_vals.clear(); g_ns.clear(); g_h.clear();
    g_pages = pages; g_init = false; g_stats = NvsSimStats();
    g_fail_after = -1; g_fail_one = -1; g_cut_after = -1; g_dead = false; g_fail_commit = false; g_fail_erase = false; g_fail_erase_once = false; g_cut_at_commit = false; g_cut_after_erases = -1; g_erase_fail_at = -1; g_dead_page = -1; g_open_fail_at = -1; g_commit_fail_at = -1; g_failed_opens = 0; g_hatch_polls = 0; g_delay_us = 0; g_base = nullptr; g_depth = 0; g_log.clear(); g_timer = SimTimer(); g_init_err = ESP_OK; g_erase_calls = 0;
}
void nvs_sim_power_cycle(void) { g_h.clear(); g_init = false; g_dead = false; g_cut_after = -1; g_fail_one = -1; g_fail_erase_once = false; g_cut_at_commit = false; g_cut_after_erases = -1; g_erase_fail_at = -1; g_dead_page = -1; g_open_fail_at = -1; g_commit_fail_at = -1; g_hatch_polls = 0; g_timer = SimTimer(); }
bool nvs_sim_fill_blob(const char* ns, const char* key, size_t len) {
    g_ns[ns] = 1;
    Val v{4, 0, "", span(4, len)};
    if (used() + v.entries > capacity()) return false;
    g_vals[mk(ns, key)] = v;
    return true;
}
size_t nvs_sim_free_entries(void) { return capacity() - used(); }
bool nvs_sim_has(const char* ns, const char* key) { return g_vals.count(mk(ns, key)) != 0; }
bool nvs_sim_get_str(const char* ns, const char* key, std::string* out) {
    auto it = g_vals.find(mk(ns, key));
    if (it == g_vals.end() || it->second.type != 3) return false;
    *out = it->second.str;
    return true;
}
void nvs_sim_fail_after_sets(int n) { g_fail_after = n; }
void nvs_sim_fail_one_set(int n) { g_fail_one = n; }
void nvs_sim_cut_after_sets(int n) { g_cut_after = n; g_dead = false; }
void nvs_sim_clear_faults(void) { g_fail_after = -1; g_fail_one = -1; g_cut_after = -1; g_dead = false; g_fail_commit = false; g_fail_erase = false; g_fail_erase_once = false; g_cut_at_commit = false; g_cut_after_erases = -1; g_erase_fail_at = -1; g_dead_page = -1; g_open_fail_at = -1; g_commit_fail_at = -1; }
void nvs_sim_fail_commit(bool on) { g_fail_commit = on; }
void nvs_sim_cut_at_commit(void) { g_cut_at_commit = true; }
void nvs_sim_fail_erase(bool on) { g_fail_erase = on; }
void nvs_sim_fail_one_erase(void) { g_fail_erase_once = true; }
bool nvs_sim_get_num(const char* ns, const char* key, uint32_t* out) {
    auto it = g_vals.find(mk(ns, key));
    if (it == g_vals.end() || (it->second.type != 1 && it->second.type != 2)) return false;
    *out = it->second.num;
    return true;
}
bool nvs_sim_erase_key(const char* ns, const char* key) { return g_vals.erase(mk(ns, key)) != 0; }
std::string nvs_sim_dump(const char* ns) {
    std::string out, pre = std::string(ns) + "\x01";
    for (auto& kv : g_vals) {
        if (kv.first.compare(0, pre.size(), pre) != 0) continue;
        out += kv.first.substr(pre.size()) + "=";
        out += kv.second.type == 3 ? kv.second.str : std::to_string(kv.second.num);
        out += ";";
    }
    return out;
}
void nvs_sim_log_clear(void) { g_log.clear(); }
size_t nvs_sim_log_size(void) { return g_log.size(); }
std::string nvs_sim_log_entry(size_t i) { return i < g_log.size() ? g_log[i] : std::string(); }
void nvs_sim_depth_mark(const void* base) { g_base = (const char*)base; g_depth = 0; }
size_t nvs_sim_depth(void) { return g_depth; }
NvsSimStats nvs_sim_stats(void) { return g_stats; }

// ---- the revert timer (esp_timer.h stub) ----
esp_err_t esp_timer_create(const esp_timer_create_args_t* a, esp_timer_handle_t* h) {
    g_timer = SimTimer();
    g_timer.cb = a->callback; g_timer.arg = a->arg; g_timer.exists = true;
    *h = &g_timer;
    return ESP_OK;
}
esp_err_t esp_timer_start_once(esp_timer_handle_t h, uint64_t d) { h->armed = true; h->delay_us = d; h->deadline_us = g_clock_us + d; h->starts++; return ESP_OK; }
esp_err_t esp_timer_stop(esp_timer_handle_t h) { h->armed = false; h->stops++; return ESP_OK; }
esp_err_t esp_timer_delete(esp_timer_handle_t h) { h->exists = false; h->armed = false; return ESP_OK; }
bool nvs_sim_timer_exists(void) { return g_timer.exists; }
bool nvs_sim_timer_armed(void) { return g_timer.exists && g_timer.armed; }
uint64_t nvs_sim_timer_delay_us(void) { return g_timer.delay_us; }
int nvs_sim_timer_starts(void) { return g_timer.starts; }
int nvs_sim_timer_stops(void) { return g_timer.stops; }
void nvs_sim_timer_force_arm(void) { if (g_timer.exists) { g_timer.armed = true; } }
void nvs_sim_clock_advance_us(uint64_t us) {
    uint64_t target = g_clock_us + us;
    while (nvs_sim_timer_armed() && g_timer.deadline_us <= target) {   // the callback may arm the timer again, for a later time
        if (g_timer.deadline_us > g_clock_us) g_clock_us = g_timer.deadline_us;
        nvs_sim_timer_fire();
    }
    g_clock_us = target;
}
bool nvs_sim_timer_fire(void) {
    if (!nvs_sim_timer_armed()) return false;
    g_timer.armed = false;
    g_timer.cb(g_timer.arg);
    return true;
}

// ---- added for the stopped-command tests ----
bool nvs_sim_put_u8(const char* ns, const char* key, uint8_t v) {   // a record an older version left, written behind the code's back
    g_ns[ns] = 1;
    Val x{1, v, "", 1};
    g_vals[mk(ns, key)] = x;
    return true;
}
void nvs_sim_cut_after_erases(int n) { g_cut_after_erases = n; g_dead = false; }
void nvs_sim_hatch_hold(int polls) { g_hatch_polls = polls; }
int nvs_sim_hatch_poll(void) { if (g_hatch_polls > 0) { g_hatch_polls--; return 1; } return 0; }
void nvs_sim_delay_ms(uint32_t ms) { g_delay_us += (uint64_t)ms * 1000ULL; }
int64_t nvs_sim_time_us(void) { return (int64_t)(g_clock_us + g_delay_us); }

// ---- added for the button's erase that fails ----
void nvs_sim_erase_fault(int at, int kind, int page_mod, int page_salt) { g_erase_fail_at = at; g_erase_fail_kind = kind; g_page_mod = page_mod < 1 ? 1 : page_mod; g_page_salt = page_salt; g_dead_page = -1; }
void nvs_sim_fail_rw_open_at(int n) { g_open_fail_at = n; }
void nvs_sim_fail_commit_at(int n) { g_commit_fail_at = n; }
int nvs_sim_failed_opens(void) { return g_failed_opens; }
