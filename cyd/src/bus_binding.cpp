/*
 * bus_binding.cpp — see bus_binding.h.  [SPEC:CXC-REPOINT]
 *
 * The ESP-IDF sibling of config_source.cpp, and deliberately shaped like it (it also builds on the Arduino controllers of
 * firmware/reactive_core, by reference: see THE SEAM below):
 * NVS-resident, resolve-once, loud-refusal-never-silent-fallback, validate-on-
 * write.  It persists TWO tiers of the binding record, reads the escape-hatch
 * GPIO, arms the commit-confirmed revert timer, and hands the read sites the
 * active tier's addresses.  Every DECISION it makes it delegates to the pure,
 * host-tested bus_binding_core.* — this file adds no policy the selftest cannot
 * see.
 *
 * NVS KEY LAYOUT (namespace "composeio", the SAME one config_source uses so
 * recovery erases ONE namespace).  Two tiers, letter 'd' (per-device) / 'g'
 * (global), same fields.  Keys are <=15 chars (the NVS ceiling):
 *   bus.<t>.name  bus.<t>.mqtt  bus.<t>.store  bus.<t>.docs   (the binding)
 *   bus.<t>.pname bus.<t>.pmqtt bus.<t>.pstore bus.<t>.pdocs  (last known-good)
 *   bus.<t>.state (u8: 0 Empty, 1 Confirmed, 2 Trial, 3 Reverting)  bus.<t>.seq (u32)  bus.<t>.reverts (u32)
 *   bus.<t>.why (str)   bus.<t>.deny (u32<-u16)  bus.<t>.tfp (u32<-u16)
 * The Arduino controllers' own earlier copy of this file wrote the same keys through Arduino's Preferences (putUChar: u8,
 * putUInt: u32, putString: str), so a controller's stored record is read by this file as the same binding, and the types
 * written here are the ones Preferences reads back.
 * `bus.<t>.tfp` is ONE field beyond spec-74's original key list — it holds the
 * fingerprint the consecutive-revert counter is counting, which makes the
 * bounce latch exact.  `bus.d.reverts`/`bus.g.reverts` are 13 chars, `tfp` is
 * 9 — comfortably inside 15 ([CXC-REPOINT-PRECEDENCE] key-length-note).
 *
 * WHAT IS STORED, AND WHAT THE NEXT BOOT DOES WITH A STORE THAT STOPPED HALF WAY: see store_record().  In short: the board
 * says what was stored; a store that fails never makes it leave the binding it is running on (a confirm that cannot be
 * stored stays a trial the next boot starts again; a revert that cannot be stored is not restarted on and is tried
 * again; a revert that has begun reads as the previous binding, never as a mix); and a command that stops half way leaves
 * the tier's old binding whole (the record holds two whole bindings, the current and the previous, and `state` Reverting
 * makes it read as the previous one while the current is rewritten).  A revert of the first-ever trial of a tier makes the
 * tier Empty.
 * Once a revert is stored the trial is over: an echo or a store note that arrives before the answer and the restart confirms
 * nothing, so "reverted" is never followed by "confirmed", and the next boot is what the last answer said.  While a trial is
 * open, a command for the tier it runs on is judged against the binding the board runs, not against what the store holds.
 * NOT COVERED: firmware from before `state` 3 (Reverting) reading a record that a stopped command or revert left; see
 * "Older firmware" at store_record().
 *
 * ⚠ BENCH-UNVERIFIED LIVE PATH.  A green compile proves none of: NVS survives
 * a reboot, the store+broker round-trip confirms, the timer reverts within the
 * window, or a held GPIO clears the right tier.  Those are [CXC-REPOINT-AC-*],
 * the flash-and-bench gate the host selftest cannot stand in for.
 */

#include "bus_binding.h"
#include "bus_binding_core.h"

/* THE SEAM.  This one file is the glue of every board that runs the binding: the ESP-IDF displays (cyd/) and the Arduino
 * controllers (firmware/reactive_core/, which compile it by reference through bus_binding_glue_canonical.cpp).  What differs
 * between them is exactly what is listed below, and the default of each is what the displays do, so a display's image does
 * not change.  A platform that is not a display defines BUS_BINDING_SEAM before it includes this file, and then supplies:
 *   - the board constants (CXC_ESCAPE_HATCH_*, CXC_HAS_CAPTIVE_PORTAL), the compiled storage address BUS_STORAGE_URL and
 *     BUS_BINDING_FLOOR_MQTT(out, cap), which writes the compiled broker address: without BUS_BINDING_SEAM they come from
 *     bus_binding_board.h and wifi_config.h (MQTT_BROKER_URI, BUS_STORAGE_URL);
 *   - BUS_BINDING_REVERT_ON_TICK (default 0): 1 on a board whose publish may be used from one task only.  The elapsed window
 *     is then taken by bus_binding_tick(), which publishes the answer; if the tick has not taken it within kTickGraceUs, the
 *     timer's task stores the revert and restarts WITHOUT publishing.  0: the timer's task does it all and publishes;
 *   - BUS_BINDING_ERASE_ON_NVS_ERROR (default 1): 0 on a board whose startup code has already opened NVS (and erased it on a
 *     version error), so that this file never erases the store. */
#ifdef BUS_BINDING_SEAM
/* supplied by the platform */
#else
#include "bus_binding_board.h"
#include "wifi_config.h"
#define BUS_BINDING_FLOOR_MQTT(out, cap) snprintf((out), (cap), "%s", MQTT_BROKER_URI)
#endif
#ifndef BUS_BINDING_REVERT_ON_TICK
#define BUS_BINDING_REVERT_ON_TICK 0
#endif
#ifndef BUS_BINDING_ERASE_ON_NVS_ERROR
#define BUS_BINDING_ERASE_ON_NVS_ERROR 1
#endif

#include <atomic>
#include <cstdio>
#include <cstring>

#include "esp_log.h"
#include "esp_timer.h"
#include "esp_system.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "driver/gpio.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

static const char* TAG = "bus_binding";

#define CXC_NVS_NAMESPACE "composeio"

/* ------------------------------------------------------------------ */
/* Module state                                                        */
/* ------------------------------------------------------------------ */

static bool       s_resolved = false;
static BusBinding s_active;
static BindSource s_source = BindSource::Unknown;
static bool       s_is_trial = false;
static BindTier   s_active_tier = BindTier::Compiled;

static bool s_button_forced = false;   /* this boot bypasses both NVS tiers */
static bool s_button_cleared = false;  /* every tier the press asked for is gone; drives the panel feedback */

static char s_device_id[24] = "";
static char s_ns_perdev[96] = "";      /* _device/<id>/bus            */
static char s_ns_broadcast[32] = "";   /* _device/broadcast/bus       */
static char s_ns_status[96] = "";      /* _device/<id>/status         */
static char s_ns_confirm[96] = "";     /* _device/<id>/bus_confirm    */
static BusBindingPublishFn s_publish = nullptr;

/* trial confirm bookkeeping */
/* Read on the MQTT task (echo, store notes, commands), the main loop (the tick, store notes) and the timer task (the revert);
 * written under s_cmd_busy, or at boot.  Atomic like the flag and s_trial_proven next to it. */
static std::atomic<bool> s_trial_active(false);
static uint32_t s_trial_seq = 0;
static bool     s_store_ok = false;
static bool     s_echo_ok = false;
/* [CXC-REPOINT-CONFIRM] whether the store plane must be genuinely exercised.
 * True under config:http (a 200+body is required); false under config:bus /
 * config:cached, where the store is never fetched and the trial confirms on
 * the broker echo ALONE ([CXC-REPOINT-AMEND-CONFIG-BUS]).  Defaults true so a
 * trial is never accidentally confirmed on a half-exercised gate. */
static bool     s_store_required = true;
/* the config-source name recorded when the store plane is vacuous, so the
 * confirm ack can DISCLOSE a broker-only confirm (Note 2). */
static char     s_store_note[16] = "";
static char     s_pending_reason[24] = "timeout";
static bool     s_reason_explicit = false;  /* a specific cause was recorded */
static esp_timer_handle_t s_revert_timer = nullptr;
/* The tier's counters as the trial boot read them.  A revert is computed from these and from the trial binding in RAM,
 * never from what an earlier, failed attempt left in the store, so a revert that is tried again counts once. */
static uint32_t s_trial_reverts = 0;
static uint16_t s_trial_tfp = 0;
static uint16_t s_trial_deny = 0;
/* Both planes have held for this trial (set once, never cleared during the boot).  From then on the revert does nothing,
 * whatever the store did with the confirm: a store that cannot take the confirm never turns it into a revert. */
static std::atomic<bool> s_trial_proven(false);
/* A confirm or a revert that could not be stored is said once, not at every new try. */
static bool     s_confirm_failure_said = false;
static bool     s_revert_failure_said = false;
/* A revert that cannot be stored is tried again after this; one that finds the store taken looks again after this. */
static constexpr uint64_t kRevertRetryUs = 30ULL * 1000000ULL;
static constexpr uint64_t kRevertLookAgainUs = 1ULL * 1000000ULL;
#if BUS_BINDING_REVERT_ON_TICK
/* The window has elapsed and the revert has not begun: the tick takes it (and publishes), or, after kTickGraceUs, the timer's
 * task does (and does not).  Whoever swaps it from true to false runs the revert; the other finds nothing. */
static std::atomic<bool> s_window_elapsed(false);
/* 90 seconds.  The loop task can be inside a store fetch when the window ends, and the tick waits for it.  esp_http_client's
 * timeout_ms (10,000 in config_fetch.cpp) holds for each step on the socket, not for the whole request.  Before the tick the
 * loop runs at most two fetches in a row (the own file, then the default after a 404).  The slow one: the name look-up (up to 21 s:
 * 7 s for each of three DNS servers, lwIP dns.c; none if the store is given as an address) + the connect 10 + the request 10 +
 * the first read of the headers 10 = 51 s; the second reuses the look-up: 30 s; about 81 s in all.  Read from the ESP-IDF 5.5 sources
 * (esp_http_client.c, esp-tls, lwIP dns.c); the IDF 4.4 under the Arduino core is assumed to behave the same, not read.
 * Not bounded at all: a server that sends the headers or the body a few bytes at a time (each read gets its own 10 s).  A loop
 * blocked for longer than this still reverts, correctly, but without the message.  The price: a loop that is really hung reverts
 * 90 s after the window. */
static constexpr uint64_t kTickGraceUs = 90ULL * 1000000ULL;
#endif

static void default_reboot(void) {
    ESP_LOGW(TAG, "restarting to apply/revert bus binding");
    vTaskDelay(pdMS_TO_TICKS(50));   /* let a final publish flush */
    esp_restart();
}
static BusBindingRebootFn s_reboot = default_reboot;

/* The command's big locals (the tier view, the record, two bindings, the parse result: about 2 KB together) are NOT on
 * the stack.  The command runs on the 5120-byte MQTT task, below the MQTT client's own frames and above the NVS library's,
 * and with them in the frame it measured 2288 bytes (Xtensa), plus 720 more in load_view.  They are one file-scope scratch,
 * used by one store at a time: s_cmd_busy is taken before it is touched and given back on every way out.  The command
 * clears it at the start; the confirm and the revert use only its record, which load_record fills whole.
 *
 * The same flag covers every write of a tier's record: the command, the confirm of a trial (main loop or MQTT task) and the
 * revert timer's task.  A confirm that finds it taken leaves the work to the next echo (every 2 s); a revert that finds it
 * taken looks again after a second.  A command that finds it taken is answered `bus REFUSED: busy`.  Not covered: the
 * button's erase, which runs once in bus_binding_boot_init, before any command is accepted or any timer exists. */
struct CmdScratch {
    BindTierView    pd;
    BindRecord      r;
    BusBinding      base;
    BusBinding      newb;
    BindParseResult p;
};
static CmdScratch s_cmd;
static std::atomic<bool> s_cmd_busy(false);

static void ack(const char* msg) {
    if (s_publish && s_ns_status[0]) s_publish(s_ns_status, msg);
}

void bus_binding_set_reboot(BusBindingRebootFn reboot) {
    s_reboot = reboot ? reboot : default_reboot;
}

/* ------------------------------------------------------------------ */
/* NVS plumbing                                                        */
/* ------------------------------------------------------------------ */

static void ensure_nvs(void) {
    esp_err_t e = nvs_flash_init();
#if BUS_BINDING_ERASE_ON_NVS_ERROR
    if (e == ESP_ERR_NVS_NO_FREE_PAGES || e == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        nvs_flash_erase();
        nvs_flash_init();
    }
#else
    /* The startup code of this board has opened NVS already (and erased it on a version error, once, before any code of
     * ours ran); a second nvs_flash_init() of an open partition returns ESP_OK and touches nothing.  If it returns an error
     * the store is not usable, and every open below fails and says so: this file never erases. */
    (void)e;
#endif
}

static char tier_letter(BindTier t) {
    return t == BindTier::PerDevice ? 'd' : 'g';
}

static void keyname(char* out, size_t cap, BindTier t, const char* field) {
    /* bus.<t>.<field> — always <=15 chars for the fields we use */
    snprintf(out, cap, "bus.%c.%s", tier_letter(t), field);
}

static void nvs_get_string(nvs_handle_t h, BindTier t, const char* field,
                           char* dst, size_t cap) {
    dst[0] = '\0';
    char k[16];
    keyname(k, sizeof(k), t, field);
    size_t len = cap;
    if (nvs_get_str(h, k, dst, &len) != ESP_OK) dst[0] = '\0';
}

/* The nvs_set_* below write a key only when it does not already hold the value: a store writes what changes, and a
 * store that fails has not touched what it did not need to change. */
static esp_err_t nvs_set_string(nvs_handle_t h, BindTier t, const char* field,
                                const char* val) {
    char k[16];
    keyname(k, sizeof(k), t, field);
    const char* v = val ? val : "";
    char cur[kBindUriMax];   /* the longest field */
    size_t len = sizeof(cur);
    if (nvs_get_str(h, k, cur, &len) == ESP_OK && strcmp(cur, v) == 0) return ESP_OK;
    return nvs_set_str(h, k, v);
}

static uint32_t nvs_get_num(nvs_handle_t h, BindTier t, const char* field) {
    char k[16];
    keyname(k, sizeof(k), t, field);
    uint32_t v = 0;
    nvs_get_u32(h, k, &v);
    return v;
}

static esp_err_t nvs_set_num(nvs_handle_t h, BindTier t, const char* field,
                             uint32_t v) {
    char k[16];
    keyname(k, sizeof(k), t, field);
    uint32_t cur = 0;
    if (nvs_get_u32(h, k, &cur) == ESP_OK && cur == v) return ESP_OK;
    return nvs_set_u32(h, k, v);
}

static esp_err_t nvs_set_state(nvs_handle_t h, const char* k, BindState st) {
    uint8_t cur = 0;
    if (nvs_get_u8(h, k, &cur) == ESP_OK && cur == (uint8_t)st) return ESP_OK;
    return nvs_set_u8(h, k, (uint8_t)st);
}

/* True when the store already holds, key for key, what store_record() would leave there: every key the mode writes has the
 * value the record gives it, and `state` holds the record's state.  Nothing is erased, written or committed then (a repeated
 * identical command, or a confirm or a revert of what the store already says).  The keys are the ones store_record() writes. */
static bool str_key_equals(nvs_handle_t h, BindTier t, const char* field, const char* val) {
    char k[16];
    keyname(k, sizeof(k), t, field);
    char cur[kBindUriMax];
    size_t len = sizeof(cur);
    return nvs_get_str(h, k, cur, &len) == ESP_OK && strcmp(cur, val ? val : "") == 0;
}
static bool num_key_equals(nvs_handle_t h, BindTier t, const char* field, uint32_t v) {
    char k[16];
    keyname(k, sizeof(k), t, field);
    uint32_t cur = 0;
    return nvs_get_u32(h, k, &cur) == ESP_OK && cur == v;
}

/* Load one tier's full record.  A tier with no `state` key is Empty. */
static bool load_record(BindTier t, BindRecord* r) {
    memset(r, 0, sizeof(*r));
    nvs_handle_t h;
    if (nvs_open(CXC_NVS_NAMESPACE, NVS_READONLY, &h) != ESP_OK) return false;

    char k[16];
    keyname(k, sizeof(k), t, "state");
    uint8_t st = 0;
    if (nvs_get_u8(h, k, &st) != ESP_OK) { nvs_close(h); return false; }
    r->state = (BindState)st;

    nvs_get_string(h, t, "name",  r->cur.name,  sizeof(r->cur.name));
    nvs_get_string(h, t, "mqtt",  r->cur.mqtt,  sizeof(r->cur.mqtt));
    nvs_get_string(h, t, "store", r->cur.store, sizeof(r->cur.store));
    nvs_get_string(h, t, "docs",  r->cur.docs,  sizeof(r->cur.docs));
    nvs_get_string(h, t, "pname",  r->prev.name,  sizeof(r->prev.name));
    nvs_get_string(h, t, "pmqtt",  r->prev.mqtt,  sizeof(r->prev.mqtt));
    nvs_get_string(h, t, "pstore", r->prev.store, sizeof(r->prev.store));
    nvs_get_string(h, t, "pdocs",  r->prev.docs,  sizeof(r->prev.docs));
    r->seq     = nvs_get_num(h, t, "seq");
    r->reverts = nvs_get_num(h, t, "reverts");
    r->deny    = (uint16_t)nvs_get_num(h, t, "deny");
    r->tfp     = (uint16_t)nvs_get_num(h, t, "tfp");
    nvs_get_string(h, t, "why", r->why, sizeof(r->why));
    nvs_close(h);
    /* A revert that has begun (its first write) reads as the binding it goes back to, whatever the keys of the current
     * binding hold: they may be half written.  So a next boot is never a trial on a mix of two bindings. */
    if (r->state == BindState::Reverting) { r->cur = r->prev; r->state = BindState::Confirmed; }
    /* An older version reverted a first-ever trial to its empty `prev` and left the tier Confirmed with empty addresses.
     * Such a record is read as Empty: the board falls to the next tier or the compiled address.  Nothing is written;
     * the record is rewritten by the next command or revert. */
    if (r->state == BindState::Confirmed && binding_is_empty(&r->cur)) r->state = BindState::Empty;
    return true;
}

/* Write one tier's record.  True only when every key that had to change was written and committed.
 *
 * The flash library writes each key at once, in nvs_set_*(); nvs_commit() cannot take a write back.  So a store that
 * stops half way (a full store, a failed commit, a power cut) leaves the keys it did write.  A key that already holds the
 * value is not written.  The `state` key is what makes a record readable as one thing: load_record() reads its value as
 * Empty (no record), Confirmed, Trial, or Reverting (a revert has begun: the record reads as its `prev`, whatever the keys
 * of the current binding hold).  What a stop leaves, and what the NEXT boot does with it, depends on who stores:
 *
 *  Command (a new trial, or a binding cached on the other tier).  The record holds two whole bindings (current and
 *    previous), so the old one is kept while the new one is written: the previous-binding keys = the binding the tier holds
 *    now (the caller sets `prev`; empty for a tier that held none), written while the record still reads as before; then
 *    `state` Reverting, from which moment the record reads as that same binding out of the previous-binding keys (a tier that holds
 *    a Trial the board does not run keeps its own previous binding there, and reads as it after a stop); then `seq`,
 *    the bookkeeping keys that differ, and the keys of the new binding; then `state` (Trial, or Confirmed for a cached
 *    binding) LAST; then the commit.  Nothing is erased.  Over a tier whose `state` key is absent or Empty (decided by what the key
 *    holds, not by `prev`) `state` Reverting is NOT written: until `state` is written last such a tier reads as no record, for
 *    this firmware and for every older one; a commit that fails puts `state` back to Empty there, to Reverting elsewhere.
 *    A stop before the last `state` write leaves the old binding whole,
 *    and the tier reads as before (a tier that held none reads as Empty); a stop at the commit that fails (not a power cut)
 *    writes `state` Reverting again, best effort, so that the keys already in do not stand as the new binding; a power cut
 *    after the last `state` write leaves the new binding whole.  The bookkeeping keys (reverts, deny, tfp, why) are those of
 *    the record the caller loaded, so for a tier with a record nothing differs and nothing is written, and the three-revert
 *    latch is untouched by a stop.  For a tier with NO `state` key the caller holds zeros, which are written (after `state`
 *    Reverting): such a tier has no record, and old counters do not come back to life without one.  `seq` is written
 *    before the new binding, so a stop after it and a second try show a number one higher than without the stop: it counts
 *    the tries that were begun, and never goes back.
 *  Confirm (computed from the binding the board runs on, not from what the store holds).  The bookkeeping keys that
 *    change (reverts, deny, tfp, why: normally none of them), then the keys of the binding that differ, then `state`.
 *    A store that is still Trial or Reverting (a revert of this trial stopped half way) needs nothing else: a stop leaves
 *    the trial whole (next boot: a trial of the same address again, with its window and its timer) or, if the revert had
 *    begun, the previous binding whole.  A store that is Confirmed or Empty (a revert that went as far as its last write,
 *    and lost the commit) is made Reverting first, so a stop while the keys of the binding are put back reads as the
 *    previous binding, never as a mix.  A stop after the `state` write (the commit) leaves the confirmed record whole.
 *  Revert (computed from the trial binding in RAM and the counters the trial boot read).  First `state` = Reverting,
 *    then the keys of the binding that differ from `prev`, then the counters (reverts, deny, tfp, why), then `state`
 *    Confirmed.  A stop before the first write leaves the trial whole.  A stop after it leaves a record that reads as the
 *    previous binding whole: the next boot is that binding, not a trial, with no timer, and the board has not restarted.
 *    The counters are written after the binding keys: a stop before them leaves them as the trial boot read them (the
 *    revert is not counted yet), a stop among them leaves them half changed, and the board's own retry writes them from
 *    the counters the trial boot read, so a revert that is tried again is counted once.  A revert to nothing
 *    (the tier's first-ever trial: `prev` is empty) writes Reverting, the counters, then `state` Empty; the keys of the
 *    binding are left (an Empty tier's addresses are never read).  The tier is then Empty, the next boot falls to the next
 *    tier or the compiled address, and the counters stay, so the three-revert latch holds for a first-ever trial and a
 *    second try of the same address is a trial again until it has been reverted three times.
 * Every result is kept and the first failure stops the writing.
 *
 * Older firmware.  Firmware from before 2026-12-28 does not know the `state` value 3 (Reverting).  In that code:
 * load_record keeps any value of the byte as the state; the resolve treats every state but
 * Empty as a stored binding and only Trial as a trial; the command treats anything but Trial and Confirmed as a record it
 * may replace.  So a board that was cut in the middle of a revert or of a command (`state` 3) and is then given older
 * firmware is NOT covered.  At its next boot it runs on the keys of the current binding, which may be a mix of the trial's
 * and the previous binding's keys, as a confirmed binding: no trial, no timer, no revert.  A command for the binding that was
 * meant is not a no-op there (the record is not Confirmed): it becomes a trial whose previous binding is that mix,
 * so if the trial fails the board reverts to the mix; if it is confirmed the board runs on the whole binding it asked for.
 * The way back is that command, left to be confirmed, or the button's erase of the tier.  The host test
 * `native_bus_binding_nvs` does not run the older code; the case was run by hand, with main's code against a store cut in
 * a revert.  Nothing here changes it: older firmware cannot be taught the value.  A stopped command over a tier that holds a
 * record (a `state` key that is not Empty) now leaves such a record too, so such a stopped command followed by a downgrade is
 * affected (the downgrade procedure owes a check of the record's state).  Over a tier that reads as no record (no `state` key,
 * or Empty) a command writes no `state` before its last write, so a stopped one leaves the tier as it was and older firmware
 * finds no record there, as before the command; this is what the `no_record` test in store_record is for. */
/* Repeat: a command that repeats a binding the tier holds Confirmed (same addresses; the name may differ).  It never writes
 * `prev`, `state`, `seq` or the addresses: the only key it may write is `name`, and then the commit is asked for.  One key cannot
 * be a mix, so a stop leaves the tier reading as the old name or the new one over the same addresses, and `prev` stays the real
 * previous binding.  (A Command would write `state` Reverting first, which reads as `prev`: right only when `prev` is a copy of
 * the current binding.) */
enum class StoreMode : uint8_t { Command, Confirm, Revert, Repeat };
static bool store_record(BindTier t, const BindRecord* r, StoreMode mode) {
    ensure_nvs();
    nvs_handle_t h;
    if (nvs_open(CXC_NVS_NAMESPACE, NVS_READWRITE, &h) != ESP_OK) {
        ESP_LOGE(TAG, "nvs_open failed — binding NOT stored");
        return false;
    }
    char k[16];
    keyname(k, sizeof(k), t, "state");
    if (mode == StoreMode::Repeat) {
        esp_err_t re = ESP_OK;
        if (!str_key_equals(h, t, "name", r->cur.name)) re = nvs_set_string(h, t, "name", r->cur.name);
        if (re == ESP_OK) re = nvs_commit(h);   /* asked for also when nothing was written: it reports an earlier failure */
        nvs_close(h);
        if (re != ESP_OK) {
            ESP_LOGE(TAG, "nvs write failed (%s) - binding NOT stored", esp_err_to_name(re));
            return false;
        }
        return true;
    }
    {   /* a store writes only a changed value: a record the store already holds is not erased, written or committed */
        uint8_t cur_state = 0;
        bool same = nvs_get_u8(h, k, &cur_state) == ESP_OK && cur_state == (uint8_t)r->state;
        same = same && str_key_equals(h, t, "pname", r->prev.name) && str_key_equals(h, t, "pmqtt", r->prev.mqtt) &&
               str_key_equals(h, t, "pstore", r->prev.store) && str_key_equals(h, t, "pdocs", r->prev.docs) &&
               num_key_equals(h, t, "seq", r->seq) &&
               num_key_equals(h, t, "reverts", r->reverts) && num_key_equals(h, t, "deny", r->deny) &&
               num_key_equals(h, t, "tfp", r->tfp) && str_key_equals(h, t, "why", r->why);
        if (same && !(mode == StoreMode::Revert && r->state == BindState::Empty))
            same = str_key_equals(h, t, "name", r->cur.name) && str_key_equals(h, t, "mqtt", r->cur.mqtt) &&
                   str_key_equals(h, t, "store", r->cur.store) && str_key_equals(h, t, "docs", r->cur.docs);
        if (same) {
            /* nothing to erase or set.  The commit is still asked for (the library's commit writes no page: it only reports a
             * failure of an earlier write), so a store whose keys went in but whose commit failed is not taken for stored. */
            esp_err_t ce = nvs_commit(h);
            nvs_close(h);
            if (ce != ESP_OK) {
                ESP_LOGE(TAG, "nvs commit failed (%s) — binding NOT stored", esp_err_to_name(ce));
                return false;
            }
            ESP_LOGI(TAG, "binding record unchanged — nothing written");
            return true;
        }
    }
    esp_err_t e = ESP_OK;
    bool last_state_written = false;   /* every write is in; only the commit is left */
    /* What the KEY holds decides, not the addresses and not whether `prev` is empty: a tier whose `state` key is absent or Empty (0)
     * reads as no record, for this firmware and for every older one (any state but Empty is a stored binding on the current keys
     * there).  A command must not write `state` Reverting over such a tier: until `state` is written last, the half-written keys
     * would read as a binding for the older firmware.  A stored Confirmed record with empty addresses (read as Empty here) and a
     * stored Reverting record with an empty `prev` hold a state other than Empty: they get Reverting first, as every record does. */
    bool no_record = false;
    if (mode == StoreMode::Command) {
        uint8_t cur = 0;
        no_record = nvs_get_u8(h, k, &cur) != ESP_OK || cur == (uint8_t)BindState::Empty;
    }
    if (mode == StoreMode::Revert) {
        /* The revert's first write: from here the record reads as `prev`, so a stop in the middle of the binding keys is
         * never read as a trial on a mix. */
        e = nvs_set_state(h, k, BindState::Reverting);
    }
    if (mode == StoreMode::Confirm) {
        /* A revert that went as far as its last `state` write (the commit lost) while the board still runs the trial
         * leaves Confirmed (or Empty) on `prev`: this store is about to put the trial's address keys back, and a stop in
         * the middle of them must not leave that record with a mix.  So `state` is made Reverting (reads as `prev`)
         * first; a record that is still Trial, or already Reverting, needs nothing. */
        uint8_t cur = 0;
        if (nvs_get_u8(h, k, &cur) == ESP_OK && cur != (uint8_t)BindState::Trial && cur != (uint8_t)BindState::Reverting)
            e = nvs_set_state(h, k, BindState::Reverting);
    }
    /* the first failure stops the writing: nothing more is written after it */
#define STORE_STEP(call) do { if (e == ESP_OK) e = (call); } while (0)
    STORE_STEP(nvs_set_string(h, t, "pname",  r->prev.name));
    STORE_STEP(nvs_set_string(h, t, "pmqtt",  r->prev.mqtt));
    STORE_STEP(nvs_set_string(h, t, "pstore", r->prev.store));
    STORE_STEP(nvs_set_string(h, t, "pdocs",  r->prev.docs));
    /* A command: the previous-binding keys now hold the binding the tier held, so `state` Reverting makes the record read as it
     * while `seq` and the keys of the new binding are written; nothing is erased. */
    if (mode == StoreMode::Command && !no_record) STORE_STEP(nvs_set_state(h, k, BindState::Reverting));
    STORE_STEP(nvs_set_num(h, t, "seq",     r->seq));
    if (mode != StoreMode::Revert) {
        STORE_STEP(nvs_set_num(h, t, "reverts", r->reverts));
        STORE_STEP(nvs_set_num(h, t, "deny",    r->deny));
        STORE_STEP(nvs_set_num(h, t, "tfp",     r->tfp));
        STORE_STEP(nvs_set_string(h, t, "why", r->why));
    }
    /* A revert to nothing (the tier's first-ever trial) makes the tier Empty, and the `state` key is the whole change: the
     * binding keys are left as they are (an Empty tier's addresses are never read), so a stop before `state` leaves the
     * trial whole and not a trial on empty addresses. */
    if (!(mode == StoreMode::Revert && r->state == BindState::Empty)) {
        STORE_STEP(nvs_set_string(h, t, "name",  r->cur.name));
        STORE_STEP(nvs_set_string(h, t, "mqtt",  r->cur.mqtt));
        STORE_STEP(nvs_set_string(h, t, "store", r->cur.store));
        STORE_STEP(nvs_set_string(h, t, "docs",  r->cur.docs));
    }
    if (mode == StoreMode::Revert) {   /* the counters after the binding keys: a stop before them leaves the count as the trial boot read it */
        STORE_STEP(nvs_set_num(h, t, "reverts", r->reverts));
        STORE_STEP(nvs_set_num(h, t, "deny",    r->deny));
        STORE_STEP(nvs_set_num(h, t, "tfp",     r->tfp));
        STORE_STEP(nvs_set_string(h, t, "why", r->why));
    }
    STORE_STEP(nvs_set_state(h, k, r->state));
    last_state_written = (e == ESP_OK);
    STORE_STEP(nvs_commit(h));
#undef STORE_STEP
    /* A command whose commit failed: the keys are in, so the new binding would stand.  `state` is put back to what read as the
     * old one: Empty for a tier that read as no record, Reverting for the others (best effort: a power cut that took the commit
     * takes this write too, and then the new binding is whole).  Only after the last `state` write: a write that failed before
     * it has not put the new `state` in, and a state written then would lose the old binding. */
    if (e != ESP_OK && last_state_written && mode == StoreMode::Command)
        nvs_set_state(h, k, no_record ? BindState::Empty : BindState::Reverting);
    nvs_close(h);
    if (e != ESP_OK) {
        ESP_LOGE(TAG, "nvs write failed (%s) — binding NOT stored",
                 esp_err_to_name(e));
        return false;
    }
    return true;
}

/* Erase every key of one tier (the escape-hatch clear).  `state` goes FIRST: from then on the tier reads as no record, whatever
 * of its keys are left, so a power cut during the erase leaves the next start on the next tier or the compiled address, never on
 * an address with an empty part (the keys of the binding go before `state` in the other order).  It stops at the first error
 * other than NOT_FOUND (an open, an erase or the commit that failed) and says false: a page that failed stays unchangeable until
 * the restart, so going on would erase the keys of the other page and leave `state` behind them in flash, a record with a part
 * missing that the next start would read.  True only when every key is gone and the commit worked. */
static bool erase_tier(BindTier t) {
    ensure_nvs();
    nvs_handle_t h;
    if (nvs_open(CXC_NVS_NAMESPACE, NVS_READWRITE, &h) != ESP_OK) return false;
    static const char* kFields[] = {
        "state","name","mqtt","store","docs","pname","pmqtt","pstore","pdocs",
        "seq","reverts","why","deny","tfp" };
    char k[16];
    for (size_t i = 0; i < sizeof(kFields) / sizeof(kFields[0]); i++) {
        keyname(k, sizeof(k), t, kFields[i]);
        esp_err_t e = nvs_erase_key(h, k);   /* ESP_ERR_NVS_NOT_FOUND is fine */
        if (e != ESP_OK && e != ESP_ERR_NVS_NOT_FOUND) { nvs_close(h); return false; }
    }
    esp_err_t c = nvs_commit(h);
    nvs_close(h);
    return c == ESP_OK;
}

/* `scratch` is where the whole record is read into: a BindRecord is about 700 bytes, and the command path runs on the
 * 5120-byte MQTT task, so it passes a file-scope one instead of putting one on the stack. */
static void load_view(BindTier t, BindTierView* v, BindRecord* scratch) {
    BindRecord& r = *scratch;
    if (load_record(t, &r)) {
        v->state = r.state;
        v->binding = r.cur;
    } else {
        v->state = BindState::Empty;
        binding_clear(&v->binding);
    }
}

/* ------------------------------------------------------------------ */
/* The compiled floor (wifi_config.h) — the rescue-only default        */
/* ------------------------------------------------------------------ */

static BusBinding compiled_floor(void) {
    BusBinding b;
    binding_clear(&b);
    snprintf(b.name,  sizeof(b.name),  "compiled");
    BUS_BINDING_FLOOR_MQTT(b.mqtt, sizeof(b.mqtt));
    snprintf(b.store, sizeof(b.store), "%s", BUS_STORAGE_URL);
    /* [SPEC:CXC-STORE] document_store is retired; the vestigial docs plane
     * mirrors the store so the floor's fingerprint equals what an overlay that
     * pointed DOCUMENT_STORE_URL at bus_storage produced.  Nothing reads it. */
    snprintf(b.docs,  sizeof(b.docs),  "%s", BUS_STORAGE_URL);
    return b;
}

/* ------------------------------------------------------------------ */
/* Resolve-once                                                        */
/* ------------------------------------------------------------------ */

static void resolve(void) {
    if (s_resolved) return;
    s_resolved = true;

    ensure_nvs();
    BusBinding floor = compiled_floor();
    BindTierView pd, gl;
    BindRecord scratch;   /* once, at boot, on the task that starts the program: not the MQTT task */
    load_view(BindTier::PerDevice, &pd, &scratch);
    load_view(BindTier::Global, &gl, &scratch);

    BindResolution r = binding_resolve(&pd, &gl, &floor, s_button_forced);
    s_active = r.active;
    s_source = r.source;
    s_is_trial = r.is_trial;
    s_active_tier = r.tier;

    ESP_LOGI(TAG, "bus binding: name='%s' mqtt=%s (tier=%s source=%u trial=%d)",
             s_active.name, s_active.mqtt,
             r.tier == BindTier::PerDevice ? "per-device"
                 : r.tier == BindTier::Global ? "global" : "compiled",
             (unsigned)s_source, (int)s_is_trial);
}

/* ------------------------------------------------------------------ */
/* Read-site accessors                                                 */
/* ------------------------------------------------------------------ */

const char* bus_binding_active_mqtt(void)  { resolve(); return s_active.mqtt; }
const char* bus_binding_active_store(void) { resolve(); return s_active.store; }
const char* bus_binding_active_name(void)  { resolve(); return s_active.name; }
uint8_t     bus_binding_active_source(void){ resolve(); return (uint8_t)s_source; }
bool        bus_binding_active_is_trial(void){ resolve(); return s_is_trial; }

/* ------------------------------------------------------------------ */
/* Escape hatch + boot init                                            */
/* ------------------------------------------------------------------ */

/* Measure how long the escape-hatch button is held at boot, in ms, capped at
 * the long threshold.  Returns 0 immediately when the board has no hatch pin
 * or the button is not pressed — so a normal boot pays NOTHING. */
static uint32_t measure_hatch_hold(void) {
#if CXC_ESCAPE_HATCH_PIN >= 0
    gpio_config_t io = {};
    io.pin_bit_mask = 1ULL << CXC_ESCAPE_HATCH_PIN;
    io.mode = GPIO_MODE_INPUT;
    io.pull_up_en = CXC_ESCAPE_HATCH_ACTIVE_LEVEL == 0 ? GPIO_PULLUP_ENABLE
                                                       : GPIO_PULLUP_DISABLE;
    io.pull_down_en = CXC_ESCAPE_HATCH_ACTIVE_LEVEL == 1 ? GPIO_PULLDOWN_ENABLE
                                                         : GPIO_PULLDOWN_DISABLE;
    io.intr_type = GPIO_INTR_DISABLE;
    gpio_config(&io);

    auto pressed = []() {
        return gpio_get_level((gpio_num_t)CXC_ESCAPE_HATCH_PIN) ==
               CXC_ESCAPE_HATCH_ACTIVE_LEVEL;
    };
    if (!pressed()) return 0;   /* not held — normal boot, no delay */

    int64_t start = esp_timer_get_time();
    uint32_t held = 0;
    while (pressed()) {
        vTaskDelay(pdMS_TO_TICKS(20));
        held = (uint32_t)((esp_timer_get_time() - start) / 1000);
        if (held >= CXC_ESCAPE_HATCH_LONG_MS) break;   /* long is decisive */
    }
    return held;
#else
    return 0;
#endif
}

/* The window of a trial has elapsed without a confirm.  This runs on the esp_timer task (revert_callback), or, on a board with
 * BUS_BINDING_REVERT_ON_TICK, as revert_run(), called by the tick (may_publish) or by the timer's task after the grace
 * (not may_publish: it says nothing on the bus, neither "reverted" nor "revert not stored"; the failure is said by the next
 * try, which the tick makes, once the loop runs again).
 *  - the flag is taken, or the call looks again after a second (a command or a confirm is storing);
 *  - both planes have held (s_trial_proven): nothing to do, whatever the store did with the confirm, and the timer is not
 *    started again; a confirm that got in first has already ended the trial: nothing to do;
 *  - the revert is computed from the trial binding in RAM and the counters the trial boot read, then stored: only when it
 *    is stored is "reverted" said and the board restarted.  A revert that cannot be stored is NOT restarted on: the next
 *    boot would read the same trial again, or (once the revert has begun) the previous binding.  It says so once and tries
 *    again every 30 seconds, on the binding it is running; a record that is gone altogether has nothing to store and
 *    restarts as before.  A revert that has begun to store finishes before a confirm that arrives meanwhile can take the flag.
 *    A stored revert ends the trial (s_trial_active) under the flag: a proof that arrives after it finds no trial.
 *  - the flag is NOT given back when a restart follows (a revert that was stored, or whose record is gone): a command taken
 *    between the answer and the restart (which waits 50 ms on a board) would start to store, and the restart could land inside
 *    its store: a command cut at its commit leaves its whole new trial, and the board, which said "reverted", would boot
 *    that trial instead of the binding before.  With the flag held that command is answered `busy`, writes nothing, and the next boot is
 *    what the answer said.  (The command path holds the flag over its own restart the same way.)  The flag is given back
 *    on every way out that does not restart: no trial left (confirmed meanwhile), or a store that failed (tried again). */
#if BUS_BINDING_REVERT_ON_TICK
static void revert_run(bool may_publish) {
#else
static void revert_callback(void*) {
    const bool may_publish = true;
#endif
    if (s_trial_proven.load()) return;   /* both planes held: the revert does nothing, whatever the store did */
    if (s_cmd_busy.exchange(true)) {
        if (s_revert_timer && !s_trial_proven.load()) esp_timer_start_once(s_revert_timer, kRevertLookAgainUs);
        return;
    }
    bool trial = s_trial_active && !s_trial_proven.load();
    bool loaded = false;
    bool stored = true;
    const char* reason = s_pending_reason;
    /* [CXC-REPOINT-REVERT] name the plane that was still outstanding rather than a bare "timeout", UNLESS a more
     * specific cause (no-wifi/no-dns/store-http-<code>) was already recorded via bus_binding_note_reason. */
    if (!s_reason_explicit) reason = binding_default_reason(s_store_required, s_store_ok, s_echo_ok);
    if (trial) {
        ESP_LOGW(TAG, "commit-confirmed WINDOW ELAPSED — reverting");
        BindRecord& rr = s_cmd.r;
        loaded = load_record(s_active_tier, &rr);
        if (loaded) {
            rr.cur = s_active;
            rr.state = BindState::Trial;
            rr.reverts = s_trial_reverts;
            rr.tfp = s_trial_tfp;
            rr.deny = s_trial_deny;
            binding_revert(&rr, reason);
            stored = store_record(s_active_tier, &rr, StoreMode::Revert);
        }
        /* The trial is over once its revert is stored (or its record is gone and the board restarts): from here an echo or a
         * store note that arrives before the answer and the restart must not confirm it, or the board would say "reverted",
         * then "confirmed", and the next boot would start the trial again.  Read and written under the flag. */
        if (stored) s_trial_active = false;
    }
    if (!trial || !stored) s_cmd_busy.store(false);   /* held when a restart follows: see above */
    if (!trial) return;   /* confirmed after all: this call was already on its way */
    if (!stored) {
        ESP_LOGE(TAG, "the revert of '%s' could not be stored — NOT restarting, trying again", s_active.name);
        if (may_publish && !s_revert_failure_said) {
            s_revert_failure_said = true;
            char msg[96];
            if (binding_ack_refused(msg, sizeof(msg), "revert not stored (nvs)")) ack(msg);
        }
        if (s_revert_timer && !s_trial_proven.load()) esp_timer_start_once(s_revert_timer, kRevertRetryUs);
        return;
    }
    if (may_publish && loaded && s_publish && s_ns_status[0]) {
        char msg[96];
        if (binding_ack_reverted(msg, sizeof(msg), s_active.name, reason))
            s_publish(s_ns_status, msg);
    }
    s_reboot();
    s_cmd_busy.store(false);   /* the restart does not return on a chip; on the host test it does, and the flag is the command path's */
}

#if BUS_BINDING_REVERT_ON_TICK
/* The timer's callback, on the esp_timer task.  It never publishes: the publish of these boards belongs to the loop task.
 *  - first call (the window has elapsed): the window is offered to the tick (s_window_elapsed), and the timer is set to come
 *    back after kTickGraceUs;
 *  - second call, the tick has not taken it (the loop is hung): this task takes it, stores the revert and restarts, without
 *    publishing.  Every rule of revert_run (the flag, the proof, the stored revert, the retry) holds for both ways.
 * Nothing is done once the trial is over (confirmed, or its revert stored), so the timer does not go on offering a window. */
static void revert_callback(void*) {
    if (s_trial_proven.load() || !s_trial_active) return;
    if (s_window_elapsed.exchange(false)) {   /* the tick did not come: this is the second call */
        revert_run(false);
        return;
    }
    s_window_elapsed.store(true);
    if (s_revert_timer) esp_timer_start_once(s_revert_timer, kTickGraceUs);
}
#endif

void bus_binding_boot_init(const char* device_id, uint32_t confirm_window_s) {
    if (device_id && device_id[0])
        snprintf(s_device_id, sizeof(s_device_id), "%s", device_id);
    ensure_nvs();

    /* Two-stage escape hatch. */
    uint32_t hold = measure_hatch_hold();
    HatchAction act = binding_hatch_action(hold, CXC_ESCAPE_HATCH_SHORT_MS,
                                           CXC_ESCAPE_HATCH_LONG_MS);
    if (act == HatchAction::ClearPerDevice) {
        ESP_LOGW(TAG, "ESCAPE HATCH (short, %lums): clearing PER-DEVICE tier",
                 (unsigned long)hold);
        s_button_cleared = erase_tier(BindTier::PerDevice);
        s_button_forced = true;
        if (!s_button_cleared)
            ESP_LOGE(TAG, "ESCAPE HATCH: the per-device tier was NOT cleared (a flash step failed); this start runs on the compiled address");
    } else if (act == HatchAction::ClearBoth) {
        ESP_LOGW(TAG, "ESCAPE HATCH (long, %lums): clearing BOTH NVS tiers",
                 (unsigned long)hold);
        /* The global tier only when the per-device one is gone: after a failed erase the page that failed cannot be changed
         * until the restart, and the next start must not find the global tier half cleared on top of it. */
        bool pd_ok = erase_tier(BindTier::PerDevice);
        bool gl_ok = pd_ok && erase_tier(BindTier::Global);
        s_button_cleared = pd_ok && gl_ok;
        s_button_forced = true;
        if (!s_button_cleared)
            ESP_LOGE(TAG, "ESCAPE HATCH: the %s tier was NOT cleared (a flash step failed); this start runs on the compiled address",
                     pd_ok ? "global" : "per-device");
    }

    resolve();

    /* Arm the commit-confirmed revert timer BEFORE the network is brought up.
     * ⛔ ordering-is-load-bearing ([CXC-REPOINT-COMMIT-CONFIRMED]): a DHCP or
     * TLS hang after this point still reverts, because the timer is already
     * scheduled. */
    if (s_is_trial) {
        BindRecord r;
        if (load_record(s_active_tier, &r)) {
            s_trial_active = true;
            s_trial_seq = r.seq;
            s_store_ok = false;
            s_echo_ok = false;
            snprintf(s_pending_reason, sizeof(s_pending_reason), "timeout");

            s_trial_reverts = r.reverts;
            s_trial_tfp = r.tfp;
            s_trial_deny = r.deny;
            s_trial_proven.store(false);

            const esp_timer_create_args_t targs = {
                .callback = revert_callback,
                .arg = nullptr,
                .dispatch_method = ESP_TIMER_TASK,
                .name = "bus_revert",
                .skip_unhandled_events = false,
            };
            if (esp_timer_create(&targs, &s_revert_timer) == ESP_OK)
                esp_timer_start_once(s_revert_timer,
                                     (uint64_t)confirm_window_s * 1000000ULL);
            ESP_LOGW(TAG, "TRIAL binding '%s' (seq %lu) — revert armed at %lus",
                     s_active.name, (unsigned long)s_trial_seq,
                     (unsigned long)confirm_window_s);
        }
    }
}

bool bus_binding_button_cleared(void) { return s_button_cleared; }

/* ------------------------------------------------------------------ */
/* Confirm planes                                                      */
/* ------------------------------------------------------------------ */

/* The board has seen both planes of its trial.  The confirm is stored first, and only a stored confirm is answered.
 * The revert timer is stopped whatever the store did (the trial did prove itself), so a store that cannot take the
 * confirm never turns it into a revert.  The trial stays open: the next echo (every 2 s) tries again, and the first
 * failure is said once.  The board runs on the binding it proved; what the store holds, if the confirm did not get in, is
 * the trial, which the next boot starts again, or the previous binding whole if an earlier revert had begun (see
 * store_record).  Once both planes have held the revert does nothing (s_trial_proven), whatever the store did. */
static void try_confirm(void) {
    if (!s_trial_active) return;
    /* The EXACT gate the host test proves (binding_confirm_ready): the broker
     * echo is always required; the store plane only under config:http. */
    BindConfirmGate gate = { s_store_required, s_store_ok, s_echo_ok };
    if (!binding_confirm_ready(&gate)) return;
    s_trial_proven.store(true);              /* from here on a revert call does nothing */

    if (s_cmd_busy.exchange(true)) return;   /* a command, or the revert timer, is storing: the next echo comes back */
    bool trial = s_trial_active;             /* ended meanwhile? (read under the flag) */
    bool kept = false;
    if (trial) {
        BindRecord& r = s_cmd.r;
        if (load_record(s_active_tier, &r)) {
            /* The record is computed from the binding the board runs on, not from what the store holds: a revert that
             * stopped half way may have left a mix of the two bindings in it.  `prev` and `seq` are never written by a
             * revert, so they are read from the store; every other key is put back to what the confirm means. */
            r.cur = s_active;
            r.state = BindState::Trial;
            binding_confirm(&r);
            kept = store_record(s_active_tier, &r, StoreMode::Confirm);
        }
        if (s_revert_timer) esp_timer_stop(s_revert_timer);
        if (kept) {
            s_trial_active = false;
            s_is_trial = false;
        }
    }
    s_cmd_busy.store(false);
    if (!trial) return;
    if (!kept) {
        ESP_LOGE(TAG, "commit-confirmed: the confirm of '%s' could not be stored — staying on it, trying again", s_active.name);
        if (!s_confirm_failure_said) {
            s_confirm_failure_said = true;
            char msg[96];
            if (binding_ack_refused(msg, sizeof(msg), "confirm not stored (nvs)")) ack(msg);
        }
        return;
    }
    ESP_LOGI(TAG, "commit-confirmed: binding '%s' KEPT%s", s_active.name,
             s_store_required ? " (both planes)" : " (broker only)");
    if (s_publish && s_ns_status[0]) {
        char msg[96];
        /* Note 2: when the store plane was vacuously satisfied (config:bus /
         * cached) the ack MUST disclose it, so a half-exercised gate never
         * reads as a full two-plane confirm. */
        if (binding_ack_confirmed(msg, sizeof(msg), s_active.name, s_store_required, s_store_note))
            s_publish(s_ns_status, msg);
    }
}

void bus_binding_note_store_ok(void) {
    if (!s_trial_active) return;
    s_store_ok = true;
    /* the store plane recovered — a store-* reason recorded on an earlier
     * failed attempt is now stale; let the callback re-derive from the true
     * final plane state (e.g. broker-no-echo) if a revert still happens. */
    s_reason_explicit = false;
    try_confirm();
}

void bus_binding_note_store_vacuous(const char* config_source) {
    /* [CXC-REPOINT-CONFIRM] the store plane is not exercised under this config
     * strategy — mark it NOT required so the trial confirms on the broker echo
     * alone, and record the strategy name for the disclosing ack (Note 2). */
    s_store_required = false;
    if (config_source && config_source[0])
        snprintf(s_store_note, sizeof(s_store_note), "%s", config_source);
    if (s_trial_active) try_confirm();
}

void bus_binding_note_echo(uint32_t seq) {
    if (!s_trial_active || seq != s_trial_seq) return;
    s_echo_ok = true;
    try_confirm();
}

uint32_t    bus_binding_trial_seq(void) { return s_trial_seq; }
const char* bus_binding_confirm_namespace(void) { return s_ns_confirm; }

void bus_binding_note_reason(const char* reason) {
    if (reason && reason[0]) {
        snprintf(s_pending_reason, sizeof(s_pending_reason), "%s", reason);
        s_reason_explicit = true;   /* overrides the derived plane reason */
    }
}

/* ------------------------------------------------------------------ */
/* Control plane                                                       */
/* ------------------------------------------------------------------ */

void bus_binding_control_init(const char* device_id,
                              BusBindingPublishFn publish) {
    s_publish = publish;
    if (device_id && device_id[0])
        snprintf(s_device_id, sizeof(s_device_id), "%s", device_id);
    if (!s_device_id[0]) return;
    snprintf(s_ns_perdev, sizeof(s_ns_perdev), "_device/%s/bus", s_device_id);
    snprintf(s_ns_broadcast, sizeof(s_ns_broadcast), "_device/broadcast/bus");
    snprintf(s_ns_status, sizeof(s_ns_status), "_device/%s/status", s_device_id);
    snprintf(s_ns_confirm, sizeof(s_ns_confirm), "_device/%s/bus_confirm",
             s_device_id);
}

size_t bus_binding_control_namespaces(const char** out, size_t cap) {
    if (!s_ns_perdev[0] || !out) return 0;
    size_t n = 0;
    if (cap > n) out[n++] = s_ns_perdev;
    if (cap > n) out[n++] = s_ns_broadcast;
    return n;
}

const char* bus_binding_announce_namespace(void) { return s_ns_perdev; }

/* Note 3 ([CXC-REPOINT-PAYLOAD]): an ignored unknown key must appear on the WIRE ack, not only in an ESP_LOGW nobody
 * off-device can read: the answers built in bus_binding_core.cpp carry the mark as part of their text. */

static bool on_bus_value_locked(const char* ns, bool is_perdev, bool is_bcast, int kind,
                                const char* str) {
    /* A binding is a NAMED string payload; anything else is reported. */
    if (kind != 2 /* String */ || !str || !str[0]) {
        ESP_LOGE(TAG, "%s: expected a `bus=… mqtt=…` string — ignored", ns);
        ack("bus REFUSED (non-string value)");
        return true;
    }

    BindParseResult& p = s_cmd.p;
    p = binding_parse(str);
    if (p.status != BindParse::Ok) {
        ESP_LOGE(TAG, "%s REFUSED: %s", ns, p.error);
        char msg[96];
        if (binding_ack_refused(msg, sizeof(msg), p.error)) ack(msg);
        return true;
    }

    BindTier target = is_perdev ? BindTier::PerDevice : BindTier::Global;

    /* Is the target tier the ACTIVE tier?  A per-device publish always targets
     * the (new) active tier; a broadcast publish arms only when the per-device
     * tier is empty, otherwise it is CACHED ([CXC-REPOINT-PRECEDENCE]
     * cross-tier-caching). */
    BindTierView& pd = s_cmd.pd;
    load_view(BindTier::PerDevice, &pd, &s_cmd.r);
    bool target_is_active =
        (target == BindTier::PerDevice) ||
        (target == BindTier::Global && pd.state == BindState::Empty);

    /* Merge the partial onto what is effectively in force on the target tier.
     * Note 5: an UNPOPULATED target tier merges onto the COMPILED FLOOR — the
     * tier-independent default — NOT s_active.  Using s_active leaked the
     * per-device active binding into a never-set GLOBAL tier (a partial
     * `store=`-only publish would inherit the per-device mqtt/docs), which is a
     * cross-tier leak; a partial must apply per tier independently. */
    BindRecord& r = s_cmd.r;
    /* an Empty tier (a first-ever trial that was reverted) has no binding to merge onto, but keeps its counters */
    bool populated = load_record(target, &r) && r.state != BindState::Empty;
    /* The tier the board runs its trial on, while that trial is open (read under the flag): the command is judged against the
     * binding the board RUNS, as the confirm and the revert are, and not against what the store holds.  A revert that stopped
     * half way leaves a record that reads as the previous binding, confirmed, while the board still runs the trial: judged on
     * that, a second change would be taken as during no trial.  `prev` and `seq` stay as stored (a revert never writes them). */
    if (target == s_active_tier && s_trial_active) {
        r.cur = s_active;
        r.state = BindState::Trial;
        populated = true;
    }
    BusBinding& base = s_cmd.base;
    BusBinding& newb = s_cmd.newb;
    base = populated ? r.cur : compiled_floor();
    newb = binding_merge(&base, &p);
    if (!populated) { binding_clear(&r.cur); binding_clear(&r.prev); r.state = BindState::Empty; }

    if (p.unknown_key)
        ESP_LOGW(TAG, "%s: unknown key(s) present (UNKNOWN KEY IGNORED)", ns);

    if (!target_is_active) {
        /* cross-tier cache: validate + write as CONFIRMED, no trial, no reboot */
        /* the binding the tier holds (empty if none): a stop keeps it.  A tier that holds a Trial the board does not run (the
         * other tier won at the boot) keeps its own `prev`, the binding before that trial: the previous-binding keys must
         * hold a confirmed binding, never an unproven trial, and they are not rewritten while the record still reads Trial. */
        /* A repeat of what the tier already holds, Confirmed AS THE KEY HOLDS IT (load_record reads a Reverting record as
         * Confirmed, so the raw `state` is read here), is not a new binding: it leaves `prev` and `seq` alone and writes at most
         * the name (store_record, Repeat), and the commit is still asked for.  A Trial, a Reverting or an Empty record with the
         * same addresses is not a repeat: that one is finished below, as before. */
        bool repeat = false;
        if (populated && r.state == BindState::Confirmed && binding_addresses_equal(&r.cur, &newb)) {
            nvs_handle_t rh;
            char rk[16];
            uint8_t raw = 0;
            keyname(rk, sizeof(rk), target, "state");
            if (nvs_open(CXC_NVS_NAMESPACE, NVS_READONLY, &rh) == ESP_OK) {
                repeat = nvs_get_u8(rh, rk, &raw) == ESP_OK && raw == (uint8_t)BindState::Confirmed;
                nvs_close(rh);
            }
        }
        if (repeat) {
            char msg[96];
            r.cur = newb;
            if (!store_record(target, &r, StoreMode::Repeat)) {
                ESP_LOGE(TAG, "%s: cache write failed - nothing kept", ns);
                if (binding_ack_refused(msg, sizeof(msg), "not stored (nvs)", p.unknown_key)) ack(msg);
                return true;
            }
            if (binding_ack_cached(msg, sizeof(msg), newb.name, p.unknown_key)) {
                ack(msg);
                ESP_LOGI(TAG, "%s", msg);
            }
            return true;
        }
        if (r.state != BindState::Trial) r.prev = r.cur;
        r.cur = newb;
        r.state = BindState::Confirmed;
        char msg[96];
        if (!store_record(target, &r, StoreMode::Command)) {
            /* nothing was written: do not say "cached" */
            ESP_LOGE(TAG, "%s: cache write failed — nothing kept", ns);
            if (binding_ack_refused(msg, sizeof(msg), "not stored (nvs)", p.unknown_key)) ack(msg);
            return true;
        }
        if (binding_ack_cached(msg, sizeof(msg), newb.name, p.unknown_key)) {
            ack(msg);
            ESP_LOGI(TAG, "%s", msg);
        }
        return true;
    }

    /* the target IS active — run the commit-confirmed arm decision */
    char ackbuf[96] = "";
    BindArm a = binding_arm_trial(&r, &newb, ackbuf, sizeof(ackbuf), p.unknown_key);
    if (a == BindArm::Armed && !store_record(target, &r, StoreMode::Command)) {
        /* The trial could not be stored.  Restarting now would boot onto a trial that is not there, and the answer
         * would have said "trial".  Neither: say it was not stored and stay up. */
        char msg[96];
        ESP_LOGE(TAG, "%s: trial could not be stored — NOT restarting", ns);
        if (binding_ack_refused(msg, sizeof(msg), "not stored (nvs)", p.unknown_key)) ack(msg);
        return true;
    }
    if (ackbuf[0]) ack(ackbuf);
    switch (a) {
        case BindArm::Armed:
            /* The trial is stored (above): RESTART onto it ([CXC-REPOINT-
             * COMMIT-CONFIRMED] state-machine).  The trial boot arms the
             * revert timer in bus_binding_boot_init before wifi. */
            ESP_LOGW(TAG, "%s: %s — restarting onto trial", ns, ackbuf);
            s_reboot();
            break;
        case BindArm::NoOp:
            ESP_LOGI(TAG, "%s: %s (absorbing)", ns, ackbuf);
            break;
        case BindArm::RefusedTrial:
        case BindArm::RefusedDeny:
            ESP_LOGW(TAG, "%s: %s", ns, ackbuf);
            break;
    }
    return true;
}

bool bus_binding_on_bus_value(const char* ns, int kind, double num, bool b,
                              const char* str) {
    (void)num;
    (void)b;
    if (!ns) return false;
    bool is_perdev = s_ns_perdev[0] && strcmp(ns, s_ns_perdev) == 0;
    bool is_bcast  = s_ns_broadcast[0] && strcmp(ns, s_ns_broadcast) == 0;
    if (!is_perdev && !is_bcast) return false;   /* not a binding namespace */

    /* One command at a time: the scratch is shared.  The flag is taken with one atomic step, because this function is
     * called from the MQTT task and, on the other transports and before the scene is up, from the main loop. */
    if (s_cmd_busy.exchange(true)) {
        char msg[96];
        if (binding_ack_refused(msg, sizeof(msg), "busy")) ack(msg);
        return true;
    }
    memset(&s_cmd, 0, sizeof(s_cmd));
    bool handled = on_bus_value_locked(ns, is_perdev, is_bcast, kind, str);
    s_cmd_busy.store(false);
    return handled;
}

/* ------------------------------------------------------------------ */
/* Announce                                                            */
/* ------------------------------------------------------------------ */

uint32_t bus_binding_announce_word(void) {
    resolve();
    uint16_t fp = binding_fingerprint(&s_active);

    AnnState st = AnnState::Confirmed;
    if (s_source == BindSource::ButtonCleared) st = AnnState::Confirmed;
    else if (s_is_trial) st = AnnState::Trial;

    BindRecord r;
    uint8_t reverts = 0;
    if (s_active_tier != BindTier::Compiled && load_record(s_active_tier, &r)) {
        reverts = binding_reverts_saturated(&r);
        if (r.deny != 0) st = AnnState::Refused;
    }

    uint8_t flags = 0;
#if CXC_ESCAPE_HATCH_PIN < 0
    flags |= kFlagNoEscapeHatch;
#endif
#if CXC_HAS_CAPTIVE_PORTAL == 0
    flags |= kFlagNoCaptivePortal;
#endif
    return binding_announce_word(fp, st, s_source, reverts, flags);
}

/* ------------------------------------------------------------------ */
/* Periodic cadence                                                    */
/* ------------------------------------------------------------------ */

static uint32_t s_next_announce_ms = 0;
static uint32_t s_next_echo_ms = 0;
static constexpr uint32_t kAnnounceIntervalMs = 60000;  /* fleet census cadence */
static constexpr uint32_t kEchoIntervalMs = 2000;       /* trial confirm probe  */

void bus_binding_tick(uint32_t now_ms) {
#if BUS_BINDING_REVERT_ON_TICK
    /* The window has elapsed and the timer's task has not taken it: the revert runs here, on the task that owns the publish,
     * and says so.  It stands before the check that a publish function is set, so a revert before the network is up is valid.
     * On the controllers that order cannot be seen: control_init() sets the publish function and runs before loop() calls this
     * tick, so no tick comes while s_publish is still unset. */
    if (s_window_elapsed.exchange(false)) {
        if (s_revert_timer) esp_timer_stop(s_revert_timer);   /* the grace is not needed any more; a failed or busy revert starts its own */
        revert_run(true);
        return;   /* the restart does not return on a chip */
    }
#endif
    if (!s_publish) return;

    if (s_ns_perdev[0] && (now_ms >= s_next_announce_ms || s_next_announce_ms == 0)) {
        s_next_announce_ms = now_ms + kAnnounceIntervalMs;
        char hex[9];
        snprintf(hex, sizeof(hex), "%08lx",
                 (unsigned long)bus_binding_announce_word());
        s_publish(s_ns_perdev, hex);
    }

    /* During a trial, keep publishing the confirm seq so the broker echoes it
     * back to us — that returned value is the broker plane of [CXC-REPOINT-
     * CONFIRM].  ⚠ whether this actually confirms is a bench fact. */
    if (s_trial_active && s_ns_confirm[0] &&
        (now_ms >= s_next_echo_ms || s_next_echo_ms == 0)) {
        s_next_echo_ms = now_ms + kEchoIntervalMs;
        char seq[16];
        snprintf(seq, sizeof(seq), "%lu", (unsigned long)s_trial_seq);
        s_publish(s_ns_confirm, seq);
    }
}

/* ------------------------------------------------------------------ */
/* Reset (host-test isolation; a no-op cost in firmware)               */
/* ------------------------------------------------------------------ */

void bus_binding_reset(void) {
    s_resolved = false;
    binding_clear(&s_active);
    s_source = BindSource::Unknown;
    s_is_trial = false;
    s_active_tier = BindTier::Compiled;
    s_button_forced = false;
    s_button_cleared = false;
    s_device_id[0] = s_ns_perdev[0] = s_ns_broadcast[0] = '\0';
    s_ns_status[0] = s_ns_confirm[0] = '\0';
    s_publish = nullptr;
    s_trial_active = false;
    s_trial_seq = 0;
    s_store_ok = s_echo_ok = false;
    s_store_required = true;
    s_store_note[0] = '\0';
    s_reason_explicit = false;
    snprintf(s_pending_reason, sizeof(s_pending_reason), "timeout");
    if (s_revert_timer) { esp_timer_delete(s_revert_timer); s_revert_timer = nullptr; }
    s_reboot = default_reboot;
    s_cmd_busy.store(false);
    s_trial_proven.store(false);
#if BUS_BINDING_REVERT_ON_TICK
    s_window_elapsed.store(false);
#endif
    s_trial_reverts = 0;
    s_trial_tfp = 0;
    s_trial_deny = 0;
    s_confirm_failure_said = false;
    s_revert_failure_said = false;
    s_next_announce_ms = 0;
    s_next_echo_ms = 0;
}
