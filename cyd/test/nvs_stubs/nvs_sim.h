#pragma once
/* Controls of the NVS stand-in (nvs_sim.cpp), used by the host test only. */
#include <stddef.h>
#include <stdint.h>
#include <string>
#include "esp_err.h"
struct NvsSimStats { int sets = 0, failed_sets = 0, commits = 0, erases = 0, failed_erases = 0, failed_commits = 0; };
void nvs_sim_reset(int pages);            /* an empty partition of `pages` pages (24 KB = 6) */
void nvs_sim_power_cycle(void);           /* what a restart does: open handles are gone, written keys stay */
bool nvs_sim_fill_blob(const char* ns, const char* key, size_t len);   /* another user of the partition */
size_t nvs_sim_free_entries(void);
bool nvs_sim_has(const char* ns, const char* key);
bool nvs_sim_erase_key(const char* ns, const char* key);   /* take a key away behind the code's back (a record that is gone) */
std::string nvs_sim_dump(const char* ns);   /* every key of a namespace as "key=value;" in key order: the whole tier, to compare */
bool nvs_sim_get_str(const char* ns, const char* key, std::string* out);
void nvs_sim_fail_after_sets(int n);      /* the (n+1)th nvs_set_* after this fails, and every one after it; -1 = never */
void nvs_sim_fail_one_set(int n);         /* only the (n+1)th nvs_set_* after this fails (a transient fault); the next ones work */
void nvs_sim_cut_after_sets(int n);       /* a power cut: after n sets every write, erase and commit fails, until the next power cycle */
void nvs_sim_cut_at_commit(void);         /* a power cut at the next commit: it fails, and everything after it, until the next power cycle */
void nvs_sim_clear_faults(void);          /* every injected failure and cut off, the timer and the handles left as they are */
void nvs_sim_fail_commit(bool on);        /* nvs_commit returns an error */
void nvs_sim_fail_erase(bool on);         /* nvs_erase_key returns an error (other than "not found") until switched off */
void nvs_sim_fail_one_erase(void);        /* only the next nvs_erase_key fails (a transient fault) */
bool nvs_sim_get_num(const char* ns, const char* key, uint32_t* out);   /* a u8 or u32 key: present, and its value */
void nvs_sim_log_clear(void);             /* the log of the keys written (nvs_set_* that worked) and erased */
size_t nvs_sim_log_size(void);
std::string nvs_sim_log_entry(size_t i);  /* "set <key>" or "erase <key>" */
/* the one revert timer (esp_timer.h stub) */
bool nvs_sim_timer_exists(void);
bool nvs_sim_timer_armed(void);
uint64_t nvs_sim_timer_delay_us(void);    /* the delay of the last start */
int nvs_sim_timer_starts(void);
int nvs_sim_timer_stops(void);
void nvs_sim_timer_force_arm(void);       /* arm the timer as a late call from another task could (the race of a revert timer and a confirm) */
void nvs_sim_clock_advance_us(uint64_t us);   /* the simulated clock moves on; the timer, if armed and due by then, fires (again, if its callback arms it for a time still within) */
bool nvs_sim_timer_fire(void);            /* runs the callback if the timer is armed (a one-shot disarms first); false if it was not armed */
void nvs_sim_depth_mark(const void* base);  /* start a stack-depth measurement; base = the caller's __builtin_frame_address(0) */
size_t nvs_sim_depth(void);               /* the deepest frame any nvs_* call ran in, below the mark, in bytes */
void nvs_sim_init_error(esp_err_t e);     /* nvs_flash_init() returns this until an erase (which cures it) or until cleared with ESP_OK */
int nvs_sim_erase_calls(void);            /* how many times nvs_flash_erase() was called since the last reset */
int nvs_sim_type(const char* ns, const char* key);   /* 0 no key, 1 u8, 2 u32, 3 string: the type the key was written with */
NvsSimStats nvs_sim_stats(void);
bool nvs_sim_put_u8(const char* ns, const char* key, uint8_t v);   /* a u8 key written behind the code's back (a record an older version left) */
void nvs_sim_cut_after_erases(int n);     /* a power cut: after n nvs_erase_key calls every write, erase and commit fails, until the next power cycle */
void nvs_sim_hatch_hold(int polls);       /* the escape-hatch button reads pressed for this many polls (20 ms each in the stub's time) */
int nvs_sim_hatch_poll(void);             /* used by the gpio stub */
void nvs_sim_delay_ms(uint32_t ms);       /* used by the vTaskDelay stub */
int64_t nvs_sim_time_us(void);            /* used by the esp_timer_get_time stub */
void nvs_sim_erase_fault(int at, int kind, int page_mod, int page_salt);   /* the (at+1)th nvs_erase_key from now fails. kind 1: and every one after it; 2: only it; 3: only it, and then its page (page_mod pages, a key's page = (sum of its characters + page_salt) % page_mod) is dead: its keys can be read, not changed, until the next power cycle */
void nvs_sim_fail_rw_open_at(int n);      /* the (n+1)th read-write nvs_open from now fails */
void nvs_sim_fail_commit_at(int n);       /* the (n+1)th nvs_commit from now fails, and every one after it */
int nvs_sim_failed_opens(void);           /* read-write opens that failed since the last reset */
