/* Host test (env native_config_fallback): the boot-time fallback to the stored scene, and the stale mark that goes with it. */
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <initializer_list>
#include <cstdint>
static int live_texts = 0;                               /* texts handed out by the fake store and not yet freed */
static void test_free(void* p) { if (p) --live_texts; free(p); }
#define free(p) test_free(p)
#include "config_fallback.h"
static int fails = 0;
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++fails; } } while (0)
int main() {
    CHECK(!config_use_cache_now(false, 0));                    /* nothing failed yet */
    CHECK(!config_use_cache_now(false, 1));                    /* one miss: the store may be a moment late */
    CHECK(config_use_cache_now(false, 2));                     /* two in a row and no scene yet: the cache */
    CHECK(config_use_cache_now(false, 50));
    CHECK(!config_use_cache_now(true, 2) && !config_use_cache_now(true, 1000));   /* a scene runs: the poll never swaps it for the cache */
    CHECK(!config_use_cache_now(false, 2, true) && !config_use_cache_now(false, 50, true));   /* a trial of a new store: its failure must reach the revert path */
    CHECK(kConfigCacheAfterFailures == 2);

    /* The stale mark: the store is back with the SAME bytes, the mark went from set to clear and no scene was rebuilt. */
    ConfigStaleSync r = config_stale_sync(true, false, false);
    CHECK(r.publish && r.repaint);                             /* the announcer must hear it and the badge must leave the glass */
    r = config_stale_sync(true, false, true);
    CHECK(r.publish && !r.repaint);                            /* an animated scene redraws everything by itself */
    r = config_stale_sync(false, true, false);
    CHECK(r.publish && r.repaint);                             /* the other direction: the badge must appear */
    r = config_stale_sync(false, false, false);
    CHECK(!r.publish && !r.repaint);                           /* nothing changed: no work on every poll */
    r = config_stale_sync(true, true, false);
    CHECK(!r.publish && !r.repaint);

    /* The stale mark after a fetch that worked: only when the board runs a scene built from the bytes the store has now. */
    CHECK(!config_stale_after_fetch(true, true, false));        /* same bytes as the running scene */
    CHECK(!config_stale_after_fetch(true, false, true));        /* new bytes that build */
    CHECK(config_stale_after_fetch(true, false, false));        /* new bytes that fail to build: the mark stays set */
    CHECK(!config_stale_after_fetch(false, false, false));      /* it was not set, it does not become set here */
    CHECK(!config_stale_after_fetch(false, true, false) && !config_stale_after_fetch(false, false, true));

    /* Whole sequences, the way try_fetch_scene and the poll use the rules.  Bytes are numbers: 0 = none, a negative number is bytes
     * that fail to build.  The store answers `store` (0 = away).  Mirrors try_fetch_scene in main.cpp. */
    const int kEmptyBody = 1000000;   /* the store answers 200 with nothing in it */
    const int kWhiteBody = 1000001;   /* the store answers 200 with only white space in it */
    /* Answers that give http_fetch nothing but are not a missing file (status in the table of the body() below). */
    const int kE500 = 1000002, kE403 = 1000003, kE410 = 1000004, kNoAnswer = 1000005, kUnreadable = 1000006;
    const int kFailures[] = {kE500, kE403, kE410, kNoAnswer, kUnreadable};
    /* A file as the fake store hands it to config_pick_scene (the real two-file fetch), with the status http_fetch would leave: a
     * number is a scene (text "#<n>", status 200), 0 is a missing file (404), kEmptyBody and kWhiteBody are 200 bodies that hold
     * no scene, the others are failures that are not a 404: another status (nothing read), no answer (status 0), a 200 whose body
     * could not be read (status 200, no text). */
    struct Board {
        int running = 0;          /* R: bytes of the scene that runs, 0 = none yet */
        bool stale = false;       /* S */
        bool had_scene = false;
        uint32_t fails = 0;
        int cache = 0;            /* the stored copy */
        bool published = false;   /* the mark as last given to the announcer */
        int store_ok = 0;         /* times a fetch confirmed a trial's store check (bus_binding_note_store_ok) */
        int default_asked = 0;    /* times the default file was asked for */
        static char* body(int n, size_t* len, int* status) {
            *len = 0;
            *status = n == 0 ? 404 : n == kE500 ? 500 : n == kE403 ? 403 : n == kE410 ? 410 : n == kNoAnswer ? 0 : 200;
            if (n == 0 || n == kE500 || n == kE403 || n == kE410 || n == kNoAnswer || n == kUnreadable) return nullptr;
            char buf[32];
            const char* t = buf;
            if (n == kEmptyBody) t = "";
            else if (n == kWhiteBody) t = " \n\t\r\n";
            else snprintf(buf, sizeof buf, "#%d", n);
            ++live_texts;
            *len = strlen(t);
            return strdup(t);
        }
        /* own: the answer for the board's own file; def: the answer for the default file (only asked after a missing own file) */
        void poll(int own, bool trial = false, int def = 0) {
            size_t len = 0;
            char* t = config_pick_scene([&](size_t* n, int* st) { return body(own, n, st); },
                                        [&](size_t* n, int* st) { ++default_asked; return body(def, n, st); }, &len);
            int store = 0;
            if (t) { store = t[0] == '#' ? atoi(t + 1) : kEmptyBody; free(t); }   /* a text that is no scene would be built: it counts as bytes */
            if (store == 0) {
                ++fails;
                if (config_use_cache_now(had_scene, fails, trial) && cache > 0) {   /* the cache builds in these runs */
                    running = cache; stale = true; had_scene = true; published = stale;   /* wire_scene publishes */
                }
                return;
            }
            fails = 0; had_scene = true; if (store > 0) cache = store; ++store_ok;   /* the copy is only ever a scene that built */
            if (store == running) stale = config_stale_after_fetch(stale, true, false);
            else if (store > 0) { running = store; stale = config_stale_after_fetch(stale, false, true); published = stale; }
            else stale = config_stale_after_fetch(stale, false, false);
            if (config_stale_sync(published, stale, false).publish) published = stale;      /* sync_stale_mark */
        }
    };
    {   /* power cut: the board kept scene 7, the store is away at boot, then it returns with the same bytes */
        Board b; b.cache = 7;
        b.poll(0); CHECK(b.running == 0 && !b.stale);                  /* one miss: still the splash */
        b.poll(0); CHECK(b.running == 7 && b.stale && b.published);    /* two: the stored scene, marked */
        b.poll(0); CHECK(b.running == 7 && b.stale);                   /* store still away: it goes on, marked */
        b.poll(7); CHECK(b.running == 7 && !b.stale && !b.published);  /* the same bytes back: the mark goes, the announcer hears it */
        b.poll(0); b.poll(0); b.poll(0);                               /* store away again: the scene that runs stays, no fallback swap */
        CHECK(b.running == 7 && !b.stale && !b.published);
    }
    {   /* the store returns with new bytes that build */
        Board b; b.cache = 7; b.poll(0); b.poll(0);
        b.poll(8); CHECK(b.running == 8 && !b.stale && !b.published && b.cache == 8);
    }
    {   /* the store returns with new bytes that fail to build: the stored scene goes on and the mark stays */
        Board b; b.cache = 7; b.poll(0); b.poll(0);
        b.poll(-9); CHECK(b.running == 7 && b.stale && b.published);
        b.poll(-9); CHECK(b.running == 7 && b.stale && b.published);   /* and again */
        b.poll(0);  CHECK(b.running == 7 && b.stale && b.published);   /* away once more: unchanged */
        /* then good bytes after the failed ones: only now the mark goes */
        b.poll(8);  CHECK(b.running == 8 && !b.stale && !b.published);
    }
    {   /* good bytes, failed bytes after them: a mark that is not set does not become set */
        Board b; b.cache = 7; b.poll(0); b.poll(0); b.poll(7);
        b.poll(-9); CHECK(b.running == 7 && !b.stale && !b.published);
    }
    {   /* a trial of a new store under way: no fallback, the splash stays and its failure reaches the revert path */
        Board b; b.cache = 7; b.poll(0, true); b.poll(0, true); b.poll(0, true);
        CHECK(b.running == 0 && !b.stale);
    }
    /* what counts as a body */
    CHECK(!config_body_usable("", 0) && !config_body_usable(nullptr, 0));
    CHECK(!config_body_usable("\n", 1) && !config_body_usable(" \t\r\n\v\f ", 6));          /* only white space is empty */
    CHECK(config_body_usable("a", 1) && config_body_usable("\n a\n", 4) && config_body_usable("#", 1));
    CHECK(config_classify(nullptr, 0, 404) == ConfigAnswer::Missing);                    /* only a 404 is a missing file */
    for (int st : {0, 200, 201, 204, 206, 301, 403, 410, 500, 503}) CHECK(config_classify(nullptr, 0, st) == ConfigAnswer::Failed);
    CHECK(config_classify("", 0, 200) == ConfigAnswer::Empty && config_classify(" \n", 2, 200) == ConfigAnswer::Empty);
    CHECK(config_classify("x", 1, 200) == ConfigAnswer::Scene);
    CHECK(!config_default_file_after(ConfigAnswer::Scene) && !config_default_file_after(ConfigAnswer::Empty));
    CHECK(config_default_file_after(ConfigAnswer::Missing));
    CHECK(!config_default_file_after(ConfigAnswer::Failed));                              /* a failure is not a 404 */
    for (int empty : {kEmptyBody, kWhiteBody}) {
        {   /* the own file is empty at boot, the default file exists: two such answers load the stored copy, nothing is replaced */
            Board b; b.cache = 7;
            b.poll(empty, false, 9); CHECK(b.running == 0 && !b.stale);
            b.poll(empty, false, 9); CHECK(b.running == 7 && b.stale && b.published);
            CHECK(b.store_ok == 0 && b.cache == 7 && b.default_asked == 0);   /* no trial check, copy kept, default never asked */
            b.poll(empty, false, 9); CHECK(b.running == 7 && b.stale && b.cache == 7);
            b.poll(7); CHECK(b.running == 7 && !b.stale && b.store_ok == 1);  /* a real answer does */
        }
        {   /* the own file is empty while a scene runs, the default file exists: nothing is replaced, nothing is stored */
            Board b; b.cache = 7; b.poll(7, false, 9);
            b.poll(empty, false, 9); b.poll(empty, false, 9); b.poll(empty, false, 9);
            CHECK(b.running == 7 && !b.stale && b.cache == 7 && b.store_ok == 1 && b.default_asked == 0);
        }
        {   /* a running scene R was built from the store's own file: its copy is R's, the default never takes either */
            Board b; b.poll(5, false, 9);
            b.poll(empty, false, 9);
            CHECK(b.running == 5 && b.cache == 5 && b.default_asked == 0);
        }
        {   /* a trial: empty answers never confirm the store check and never reach the default file */
            Board b; b.cache = 7; b.poll(empty, true, 9); b.poll(empty, true, 9); b.poll(empty, true, 9);
            CHECK(b.running == 0 && b.store_ok == 0 && b.default_asked == 0);
        }
        {   /* the own file is missing and the default file is empty: a failed fetch too */
            Board b; b.cache = 7; b.poll(0, false, empty); b.poll(0, false, empty);
            CHECK(b.running == 7 && b.stale && b.store_ok == 0 && b.default_asked == 2);
        }
    }
    {   /* the own file is missing (404) and the default file is a scene: it runs, as before */
        Board b; b.cache = 7; b.poll(0, false, 9);
        CHECK(b.running == 9 && b.cache == 9 && b.store_ok == 1 && b.default_asked == 1);
        Board t; t.cache = 7; t.poll(0, true, 9);                                  /* in a trial it confirms the store check */
        CHECK(t.running == 9 && t.store_ok == 1);
    }
    {   /* the own file is missing and so is the default file: failed, nothing replaced */
        Board b; b.cache = 7; b.poll(7); b.poll(0, false, 0); b.poll(0, false, 0);
        CHECK(b.running == 7 && b.cache == 7 && !b.stale && b.default_asked == 2);
    }
    {   /* the own file is a scene: the default file is not asked; a scene that does not build changes nothing */
        Board b; b.cache = 7; b.poll(8, false, 9);
        CHECK(b.running == 8 && b.cache == 8 && b.default_asked == 0);
        b.poll(-3, false, 9);
        CHECK(b.running == 8 && b.cache == 8 && b.default_asked == 0);
    }
    for (int f : kFailures) {
        {   /* the own file fails without a 404 (500, 403, 410, no answer, unreadable 200), the default file exists: it is NOT asked,
             * at boot two such failures load the stored copy, nothing is replaced and nothing is stored */
            Board b; b.cache = 7;
            b.poll(f, false, 9); CHECK(b.running == 0 && !b.stale);
            b.poll(f, false, 9); CHECK(b.running == 7 && b.stale && b.published);
            CHECK(b.store_ok == 0 && b.cache == 7 && b.default_asked == 0);
        }
        {   /* while a scene runs: the poll keeps what runs, the default never takes its place, the copy stays */
            Board b; b.cache = 7; b.poll(7, false, 9);
            b.poll(f, false, 9); b.poll(f, false, 9); b.poll(f, false, 9);
            CHECK(b.running == 7 && !b.stale && b.cache == 7 && b.store_ok == 1 && b.default_asked == 0);
        }
        {   /* a trial: such an answer never confirms the store check and the default is not asked */
            Board b; b.cache = 7; b.poll(f, true, 9); b.poll(f, true, 9); b.poll(f, true, 9);
            CHECK(b.running == 0 && b.store_ok == 0 && b.default_asked == 0);
        }
        {   /* the own file is missing (404) and the default file fails in this way: a failed fetch, the default WAS asked */
            Board b; b.cache = 7; b.poll(0, false, f); b.poll(0, false, f);
            CHECK(b.running == 7 && b.stale && b.store_ok == 0 && b.default_asked == 2);
        }
        {   /* a good fetch after a failure of this kind runs the own file, as always */
            Board b; b.cache = 7; b.poll(f, false, 9); b.poll(8, false, 9);
            CHECK(b.running == 8 && b.cache == 8 && b.default_asked == 0 && b.store_ok == 1);
        }
    }
    CHECK(live_texts == 0);                                           /* every text that was not handed on was freed */
    printf(fails ? "config_fallback: %d FAILED\n" : "config_fallback: all pass\n", fails);
    return fails ? 1 : 0;
}
