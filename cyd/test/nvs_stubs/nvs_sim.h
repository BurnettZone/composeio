#pragma once
/* Controls of the NVS stand-in (nvs_sim.cpp), used by the host test only. */
#include <stddef.h>
#include <string>
struct NvsSimStats { int sets = 0, failed_sets = 0, commits = 0; };
void nvs_sim_reset(int pages);            /* an empty partition of `pages` pages (24 KB = 6) */
void nvs_sim_power_cycle(void);           /* what a restart does: open handles are gone, written keys stay */
bool nvs_sim_fill_blob(const char* ns, const char* key, size_t len);   /* another user of the partition */
size_t nvs_sim_free_entries(void);
bool nvs_sim_has(const char* ns, const char* key);
bool nvs_sim_get_str(const char* ns, const char* key, std::string* out);
void nvs_sim_fail_after_sets(int n);      /* the (n+1)th nvs_set_* after this fails; -1 = never */
void nvs_sim_cut_after_sets(int n);       /* a power cut: after n sets every write, erase and commit fails, until the next power cycle */
void nvs_sim_fail_commit(bool on);        /* nvs_commit returns an error */
void nvs_sim_fail_erase(bool on);         /* nvs_erase_key returns an error (other than "not found") */
void nvs_sim_depth_mark(const void* base);  /* start a stack-depth measurement; base = the caller's __builtin_frame_address(0) */
size_t nvs_sim_depth(void);               /* the deepest frame any nvs_* call ran in, below the mark, in bytes */
NvsSimStats nvs_sim_stats(void);
