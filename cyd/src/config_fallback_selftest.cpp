/* Host test (env native_config_fallback): the boot-time fallback to the stored scene, and the stale mark that goes with it. */
#include "config_fallback.h"
#include <cstdio>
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
    struct Board {
        int running = 0;          /* R: bytes of the scene that runs, 0 = none yet */
        bool stale = false;       /* S */
        bool had_scene = false;
        uint32_t fails = 0;
        int cache = 0;            /* the stored copy */
        bool published = false;   /* the mark as last given to the announcer */
        void poll(int store, bool trial = false) {
            if (store == 0) {
                ++fails;
                if (config_use_cache_now(had_scene, fails, trial) && cache > 0) {   /* the cache builds in these runs */
                    running = cache; stale = true; had_scene = true; published = stale;   /* wire_scene publishes */
                }
                return;
            }
            fails = 0; had_scene = true; cache = store;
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
    printf(fails ? "config_fallback: %d FAILED\n" : "config_fallback: all pass\n", fails);
    return fails ? 1 : 0;
}
