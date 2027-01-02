/* Host test (env native_config_cache): when the stored copy of the scene is written. */
#include "config_cache_rule.h"
#include <cstdio>
#include <cstdint>
static int fails = 0;
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++fails; } } while (0)

/* A board, with flash.  Bytes are numbers: a positive number builds, a negative number does not, 0 = nothing.  The model does what
 * try_fetch_scene and config_cache_keep do on the board, with the real rule. */
struct Board {
    int running = 0;        /* the scene that runs (0 = none yet) */
    int copy = 0;           /* the stored copy (the blob) */
    int hashc = 0;          /* the stored hash, as a class: two numbers in the same tens share length and hash */
    uint32_t stamp = 0;     /* boot number the copy was last confirmed at */
    uint32_t boots = 1;     /* this boot */
    int writes = 0;         /* flash writes of any kind (blob or number) */
    bool storable_all = true;
    bool write_fails = false;   /* every Store fails (flash full) ... */
    int fail_at = 1;            /* ... at this step: 1 the blob, 2 the hash, 3 the boot number (steps before it are written) */
    int compares = 0;           /* byte compares of the copy (a read of the whole blob into the heap) */
    CacheTrust trust;           /* the flag in RAM, the real one from the rule */

    void reboot() { ++boots; running = 0; }
    /* bytes the store (or the bus) delivered just now */
    /* What config_cache_probe finds out: length and hash first (two numbers that share a 16-bit hash have the same "class": here
     * the tens), the bytes themselves only when the copy is not yet confirmed at this boot. */
    bool probe_holds(int bytes) {
        if (copy <= 0 || copy / 10 != bytes / 10 || hashc != bytes / 10) return false;
        if (!trust.compare_needed(stamp == boots)) return true;
        ++compares;
        const bool same = copy == bytes;
        trust.compared(same);
        return same;
    }
    /* config_cache_store: blob, hash, boot number; a failure stops there and leaves what was written */
    void store(int bytes) {
        ++writes;
        const int stop = write_fails ? fail_at : 4;
        if (stop > 1) copy = bytes;
        if (stop > 2) hashc = bytes / 10;
        if (stop > 3) stamp = boots;
        trust.stored(stop > 3);
    }
    void stamp_boot() { ++writes; stamp = boots; }          /* a failed number write leaves the number old: it is compared at the next poll anyway */
    void fetch(int bytes) {
        const bool same = bytes == running;
        const bool builds = bytes > 0;
        if (!same && !builds) return;                    /* the board keeps what runs; the rule says None */
        const bool holds = same && storable_all && probe_holds(bytes);     /* config_cache_keep probes only for the bytes that run */
        CacheWrite w = config_cache_write_after_fetch(same, builds, storable_all, holds, stamp == boots);
        if (w == CacheWrite::Store) store(bytes);
        if (w == CacheWrite::StampBoot) stamp_boot();
        if (!same) running = bytes;
    }
    /* the bytes of a bad fetch go through the same rule */
    void fetch_bad(int bytes) {
        CacheWrite w = config_cache_write_after_fetch(bytes == running, false, storable_all, copy == bytes, stamp == boots);
        if (w == CacheWrite::Store) store(bytes);
        if (w == CacheWrite::StampBoot) stamp_boot();
    }
    void load_copy() { running = copy; }                 /* the board runs the stored copy: it writes nothing */
    uint32_t age() const { return boots - stamp; }       /* what the badge shows */
};

int main() {
    /* the rule, row by row */
    CHECK(config_cache_write_after_fetch(false, true, true, false, false) == CacheWrite::Store);        /* new bytes that build */
    CHECK(config_cache_write_after_fetch(false, true, true, true, true) == CacheWrite::Store);
    CHECK(config_cache_write_after_fetch(false, false, true, false, false) == CacheWrite::None);       /* new bytes that fail */
    CHECK(config_cache_write_after_fetch(false, false, true, true, false) == CacheWrite::None);
    CHECK(config_cache_write_after_fetch(true, false, true, true, true) == CacheWrite::None);          /* same, confirmed this boot */
    CHECK(config_cache_write_after_fetch(true, false, true, true, false) == CacheWrite::StampBoot);    /* same, older stamp */
    CHECK(config_cache_write_after_fetch(true, false, true, false, false) == CacheWrite::Store);       /* same, copy lacks them */
    CHECK(config_cache_write_after_fetch(false, true, false, false, false) == CacheWrite::None);       /* too big or empty */
    CHECK(config_cache_write_after_fetch(true, false, false, false, false) == CacheWrite::None);

    {   /* a good scene runs, bad bytes arrive: the good copy stays and its age stays true */
        Board b; b.fetch(7); b.reboot(); b.load_copy();             /* a power cut: the stored scene runs */
        CHECK(b.copy == 7 && b.age() == 1);
        b.fetch_bad(-9);
        CHECK(b.copy == 7 && b.stamp == 1 && b.age() == 1);         /* not 0: the copy is not the bad bytes */
        b.fetch_bad(-9); b.fetch_bad(-9);
        CHECK(b.copy == 7 && b.running == 7);
    }
    {   /* bad bytes at boot, nothing runs yet: the copy is not touched */
        Board b; b.fetch(7); b.reboot();
        b.fetch_bad(-9);
        CHECK(b.copy == 7 && b.stamp == 1);
        b.reboot(); b.load_copy();                                  /* power cut */
        CHECK(b.running == 7);                                      /* the board still has its scene */
    }
    {   /* the same bytes at every poll: no write, except one number per boot */
        Board b; b.fetch(7);
        CHECK(b.writes == 1);
        for (int i = 0; i < 1440; ++i) b.fetch(7);                  /* a day of 60 s polls */
        CHECK(b.writes == 1);
        b.reboot(); b.fetch(7);                                     /* first fetch of the next boot builds, so it is a Store */
        for (int i = 0; i < 1440; ++i) b.fetch(7);
        CHECK(b.writes == 2);
    }
    {   /* a power cut, the stored scene runs, the store returns with the same bytes: the age starts again from this boot */
        Board b; b.fetch(7); b.reboot(); b.reboot(); b.load_copy();
        CHECK(b.age() == 2 && b.writes == 1);
        b.fetch(7);
        CHECK(b.age() == 0 && b.writes == 2 && b.copy == 7);        /* one number written, not the scene */
        for (int i = 0; i < 100; ++i) b.fetch(7);
        CHECK(b.writes == 2);
    }
    {   /* new bytes that build replace the copy */
        Board b; b.fetch(7); b.fetch(8);
        CHECK(b.copy == 8 && b.running == 8 && b.writes == 2);
    }
    {   /* an earlier write failed: the next poll with the same bytes writes the copy */
        Board b; b.write_fails = true; b.fetch(7);
        CHECK(b.copy == 0 && b.running == 7);
        b.write_fails = false; b.fetch(7);
        CHECK(b.copy == 7 && b.stamp == 1);
    }
    {   /* the copy holds other bytes with the same length and hash (an earlier write was cut short): it is not taken for the scene
         * that runs, it is written again, and the age is true */
        Board b; b.fetch(71); b.reboot(); b.copy = 72; b.hashc = 7; b.running = 71;   /* the copy says 72, the board runs 71 */
        b.fetch(71);
        CHECK(b.copy == 71 && b.stamp == b.boots);
        b.fetch(71);
        CHECK(b.writes == 2);                                       /* then it is the same and confirmed: nothing more */
    }
    {   /* a scene over the size limit: the older copy stays, nothing is written at any poll */
        Board b; b.fetch(7); b.storable_all = false;
        b.fetch(8); b.fetch(8); b.fetch(8);
        CHECK(b.copy == 7 && b.running == 8 && b.writes == 1);
    }
    /* the flag itself */
    {
        CacheTrust t;
        CHECK(!t.compare_needed(true) && t.compare_needed(false));      /* not confirmed this boot: compare, as before */
        t.stored(false); CHECK(t.compare_needed(true));                 /* a write failed: compare even if confirmed this boot */
        t.compared(false); CHECK(t.compare_needed(true));               /* a compare that found a difference does not end it */
        t.compared(true); CHECK(!t.compare_needed(true));
        t.stored(false); t.stored(true); CHECK(!t.compare_needed(true));    /* a store that worked ends it */
    }
    {   /* a write fails in the boot in which the copy was stored (same length and hash, other bytes): the next poll repairs it */
        Board b; b.fetch(71); b.write_fails = true; b.fail_at = 1;
        b.fetch(72);                                                /* 72 builds and runs; its Store fails; the copy is still 71 */
        CHECK(b.copy == 71 && b.running == 72 && b.trust.unsure);
        b.write_fails = false;
        b.fetch(72);                                                /* length and hash match, but the bytes are compared */
        CHECK(b.copy == 72 && b.hashc == 7 && b.stamp == b.boots && !b.trust.unsure);
        CHECK(b.compares == 1);
        b.fetch(72);
        CHECK(b.compares == 1 && b.writes == 3);                    /* confirmed again: no more compares, no more writes */
    }
    {   /* the failure repeats at every poll: one compare and one failed write per poll, nothing else; a success ends it */
        Board b; b.fetch(71); b.write_fails = true; b.fetch(72);
        for (int i = 0; i < 9; ++i) b.fetch(72);
        CHECK(b.copy == 71 && b.compares == 9 && b.writes == 11);   /* the first store, the failed one, 9 more attempts */
        b.write_fails = false; b.fetch(72);
        CHECK(b.copy == 72 && b.compares == 10 && !b.trust.unsure);
        const int w = b.writes;
        for (int i = 0; i < 1440; ++i) b.fetch(72);
        CHECK(b.compares == 10 && b.writes == w);                   /* a day of polls: no compare, no write */
    }
    {   /* a different length after a failure needs no compare */
        Board b; b.fetch(71); b.write_fails = true; b.fetch(81);
        b.fetch(81); b.fetch(81);
        CHECK(b.copy == 71 && b.compares == 0);
        b.write_fails = false; b.fetch(81);
        CHECK(b.copy == 81 && b.compares == 0 && !b.trust.unsure);
    }
    {   /* a scene change after a failure: the new scene's Store ends the doubt; bad bytes leave it */
        Board b; b.fetch(71); b.write_fails = true; b.fetch(72);
        b.write_fails = false; b.fetch_bad(-9); b.fetch(72);    /* bad bytes arrive, then the same scene again */
        CHECK(b.copy == 72 && !b.trust.unsure);
        Board c; c.fetch(71); c.write_fails = true; c.fetch(72);
        c.fetch(-9); CHECK(c.trust.unsure);                         /* bytes that fail to build change nothing */
        c.write_fails = false; c.fetch(83);                         /* another scene that builds */
        CHECK(c.copy == 83 && c.stamp == c.boots && !c.trust.unsure);
        c.fetch(83); CHECK(c.compares == 0 && c.writes == 3);
        Board d; d.fetch(71); d.write_fails = true; d.fetch(72); d.fetch(83);   /* the next Store fails too */
        CHECK(d.trust.unsure && d.running == 83);
        d.write_fails = false; d.fetch(83);
        CHECK(d.copy == 83 && !d.trust.unsure);
    }
    {   /* a write that stopped half way */
        Board b; b.fetch(71); b.write_fails = true; b.fail_at = 2;      /* the blob is new, the hash is old: the same class here */
        b.fetch(72);
        CHECK(b.copy == 72 && b.hashc == 7 && b.stamp == b.boots && b.trust.unsure);
        b.write_fails = false; b.fetch(72);                         /* the compare finds them equal: nothing more is written */
        CHECK(b.copy == 72 && b.compares == 1 && !b.trust.unsure);
        Board c; c.fetch(71); c.write_fails = true; c.fail_at = 2; c.fetch(82);   /* blob new, hash old, other class */
        CHECK(c.copy == 82 && c.hashc == 7);
        c.write_fails = false; c.fetch(82);
        CHECK(c.hashc == 8 && c.compares == 0 && !c.trust.unsure);  /* the hash differs: written again with no compare */
        Board d; d.fetch(71); d.reboot(); d.write_fails = true; d.fail_at = 3; d.fetch(72);   /* blob and hash new, number old */
        CHECK(d.copy == 72 && d.hashc == 7 && d.stamp + 1 == d.boots && d.trust.unsure);
        d.write_fails = false; d.fetch(72);
        CHECK(d.compares == 1 && d.stamp == d.boots && !d.trust.unsure && d.writes == 3);   /* only the number is written */
    }
    {   /* a reboot ends it: the flag is RAM, and the first poll of a boot compares anyway */
        Board b; b.fetch(71); b.write_fails = true; b.fetch(72);
        b.write_fails = false; b.reboot(); b.trust = CacheTrust(); b.load_copy();   /* the copy (71) runs after a power cut */
        b.fetch(71);
        CHECK(b.compares == 1 && b.stamp == b.boots);               /* not stamped this boot: compared, as before the flag */
    }
    printf(fails ? "config_cache: %d FAILED\n" : "config_cache: all pass\n", fails);
    return fails ? 1 : 0;
}
