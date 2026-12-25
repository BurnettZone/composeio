/* config_fallback.h -- the rules for a board that keeps a stored copy of its scene (the main.cpp tiers: bands and full frame).
 *
 * 1. When does a board that cannot reach its scene store at boot take the scene it kept?
 * The engine caches every scene it fetches, but used the cache only when `config: cached` was selected: with the store away at
 * boot (a power cut and the store's host not back yet) an http board waited on a splash for ever.  Rule: before the first scene of
 * this run, after kConfigCacheAfterFailures failed fetches in a row, load the cache (marked stale); a fetch that works later
 * replaces it.  Never while a commit-confirmed trial of a new store is under way: its failure must reach the revert path.
 *
 * 2. When does the stale mark go away?  Only when the board really runs a scene built from the bytes the store has NOW.
 * R = the bytes of the scene that runs, F = what a fetch that worked just delivered, S = the mark.
 *
 *   fetch          F against R       scene_build(F)   S afterwards            scene that runs      config_stale_after_fetch
 *   ------------   ---------------   --------------   ---------------------   ------------------   ------------------------
 *   no answer      -                 -                unchanged               unchanged            (not asked: nothing came)
 *   worked         the same bytes    not tried        clear                   unchanged (R)        same_bytes: clear
 *   worked         other bytes       builds           clear                   replaced, now F      builds: clear
 *   worked         other bytes       fails            unchanged (a set mark   unchanged (R)        neither: S stays as it was
 *                                                     stays set)
 *
 * After a power cut the store usually returns the very bytes the board stored, so the poll finds "same bytes" and builds no
 * scene: nothing else would tell the announcer, or the glass, that the mark is gone.  config_stale_sync() says what to do
 * whenever the mark differs from what was last published.  A store that comes back with a newer scene this firmware cannot
 * build leaves the stored scene running AND the mark set: a cache must always be paired with a visible mark.  So the caller
 * must NOT clear the mark when the bytes arrive; it asks config_stale_after_fetch() once it knows the two facts.
 *
 * What this file does not cover: the qualia tier (qualia_main.cpp) has no stale badge, so it keeps its own behaviour (no stored
 * scene at boot).  The stored copy of the scene is written only after a scene was built from the
 * bytes (the rule is in config_cache_rule.h); bytes that do not build never replace it. */
#ifndef CONFIG_FALLBACK_H
#define CONFIG_FALLBACK_H
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>

static constexpr uint32_t kConfigCacheAfterFailures = 2;

/* 3. What counts as an answer, and when the default file is asked.  A board asks for its OWN file (displays/<id>.compose.yaml)
 * and, only if that file is missing, for the default file.  The answers:
 *   scene   an answer 200 with at least one byte that is not white space
 *   empty   an answer 200 with no body, or a body of nothing but white space (a lone newline)
 *   failed  anything else: 404, 500 or any other status, no answer at all, or an answer 200 whose body could not be read (over the
 *           32 KB limit of config_fetch.cpp, no memory for it, or a read error); http_fetch gives nothing for all of these
 * An empty answer is not a scene: it counts as a failed fetch (toward the fallback in config_use_cache_now), it does not confirm a
 * trial's store check (bus_binding_note_store_ok) and it is never built.  The store HAS the board's own file and it is empty, so
 * the default file is NOT asked: a generic scene must not replace the one that runs, nor be stored over its good copy.  Only a
 * missing own file (failed: 404, 500, no answer) goes on to the default file, as it always did.
 *
 *   own file       default file   fetch gives          running scene   stored copy   stale mark   trial store check
 *   ------------   ------------   ------------------   -------------   -----------   ----------   -----------------
 *   scene          (not asked)    own bytes            see section 2   see rule h    see section 2   confirmed
 *   empty / white  (not asked)    nothing (failed)     unchanged       unchanged     unchanged    not confirmed ("store-http-200")
 *   failed         scene          default bytes        see section 2   see rule h    see section 2   confirmed
 *   failed         empty / white  nothing (failed)     unchanged       unchanged     unchanged    not confirmed ("store-http-200")
 *   failed         failed         nothing (failed)     unchanged       unchanged     unchanged    not confirmed ("store-http-<status>"
 *                                                                                                  or "store-unreachable")
 *   200, body not  asked           as the three "failed" rows above, by what the default file answers.  Today this is a failed
 *   readable                       fetch that goes on to the default file, as for a missing own file, although the store HAS the
 *                                  file; it is stated as it is and is expected to change.
 *
 * "Nothing (failed)" at boot (no scene yet) counts toward kConfigCacheAfterFailures: after two in a row the stored copy runs,
 * marked stale (not during a trial).  While a scene runs, nothing happens: the poll keeps what runs.  "Rule h" is
 * config_cache_rule.h: bytes that build replace the stored copy, bytes that fail to build do not.  The rule is applied in
 * config_fetch, so every board that fetches its scene over http has it, qualia_display included (it has no fallback). */
inline bool config_body_usable(const char* text, size_t len) {
    for (size_t i = 0; text && i < len; ++i) {
        const char c = text[i];
        if (c != ' ' && c != '\t' && c != '\r' && c != '\n' && c != '\v' && c != '\f') return true;
    }
    return false;
}

enum class ConfigAnswer : uint8_t { Scene, Empty, Failed };

/* text: what the fetch returned (nullptr: it failed); len: its length. */
inline ConfigAnswer config_classify(const char* text, size_t len) {
    if (!text) return ConfigAnswer::Failed;
    return config_body_usable(text, len) ? ConfigAnswer::Scene : ConfigAnswer::Empty;
}

/* Is the default file asked after this answer for the board's own file?  Only when the own file is missing. */
inline bool config_default_file_after(ConfigAnswer own) { return own == ConfigAnswer::Failed; }

/* The two-file fetch.  get_own(&len) and get_default(&len) each return malloc'd, NUL-terminated text or nullptr (get_default is
 * called only when the own file is missing).  Returns the text of the first file that is a scene, or nullptr; the text of an
 * answer that is not a scene is freed.  config_fetch and the host test both run this one function. */
template <class GetOwn, class GetDefault>
char* config_pick_scene(GetOwn get_own, GetDefault get_default, size_t* out_len) {
    size_t len = 0;
    char* text = get_own(&len);
    ConfigAnswer a = config_classify(text, len);
    if (config_default_file_after(a)) {
        text = get_default(&len);
        a = config_classify(text, len);
    }
    if (a != ConfigAnswer::Scene) {
        free(text);
        text = nullptr;
        len = 0;
    }
    if (out_len) *out_len = len;
    return text;
}

/* had_scene: a fetch has worked, or the cache was loaded, in this run (a fetch that worked counts even if the scene then fails
 * to build): never fall back again, the poll keeps what runs.
 * consecutive_failures: failed fetches since the last success (this one included).  Any failed fetch counts, a 404 or a 500 from
 * a store that answers on purpose as much as no answer at all.
 * trial_active: a trial of a new store is under way. */
inline bool config_use_cache_now(bool had_scene, uint32_t consecutive_failures, bool trial_active = false) {
    return !had_scene && !trial_active && consecutive_failures >= kConfigCacheAfterFailures;
}

/* The mark after a fetch that WORKED (live from the store, not from the cache).
 * was_stale: the mark as it stood.  same_bytes: the fetched bytes are the bytes of the scene that runs.  builds: scene_build
 * made a scene from the fetched bytes (only asked when same_bytes is false).  Clear only when the board runs a scene built from
 * the bytes the store has now; otherwise the mark stays as it was. */
inline bool config_stale_after_fetch(bool was_stale, bool same_bytes, bool builds) {
    return (same_bytes || builds) ? false : was_stale;
}

struct ConfigStaleSync {
    bool publish;   /* tell the announcer the new mark */
    bool repaint;   /* redraw the rows that carry the badge */
};

/* published: the mark last given to the announcer.  now: the mark as it stands.  animated: the scene redraws the whole frame on
 * every pass, so the badge goes by itself and no repaint is asked for.  Used when the poll found the same scene (a changed scene
 * is wired anew, which publishes and repaints everything). */
inline ConfigStaleSync config_stale_sync(bool published, bool now, bool animated) {
    const bool differs = published != now;
    return ConfigStaleSync{differs, differs && !animated};
}

#endif
