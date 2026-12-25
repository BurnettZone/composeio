/* Host test (env native_config_cache): when the stored copy of the scene is written. */
#include "config_cache_rule.h"
#include <cstdio>
static int fails = 0;
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++fails; } } while (0)

/* A board, with flash.  Bytes are numbers: a positive number builds, a negative number does not, 0 = nothing.  The model does what
 * try_fetch_scene and config_cache_keep do on the board, with the real rule. */
struct Board {
    int running = 0;        /* the scene that runs (0 = none yet) */
    int copy = 0;           /* the stored copy */
    uint32_t stamp = 0;     /* boot number the copy was last confirmed at */
    uint32_t boots = 1;     /* this boot */
    int writes = 0;         /* flash writes of any kind (blob or number) */
    bool storable_all = true;
    bool write_fails = false;   /* the next Store fails (flash full) */

    void reboot() { ++boots; running = 0; }
    /* bytes the store (or the bus) delivered just now */
    /* What config_cache_probe finds out: length and hash first (two numbers that share a 16-bit hash have the same "class": here
     * the tens), the bytes themselves only when the copy is not yet confirmed at this boot. */
    bool probe_holds(int bytes) const {
        if (copy <= 0 || copy / 10 != bytes / 10) return false;
        return stamp == boots || copy == bytes;
    }
    void fetch(int bytes) {
        const bool same = bytes == running;
        const bool builds = bytes > 0;
        if (!same && !builds) return;                    /* the board keeps what runs; the rule says None */
        CacheWrite w = config_cache_write_after_fetch(same, builds, storable_all, probe_holds(bytes), stamp == boots);
        if (w == CacheWrite::Store) { ++writes; if (!write_fails) { copy = bytes; stamp = boots; } }
        if (w == CacheWrite::StampBoot) { ++writes; stamp = boots; }
        if (!same) running = bytes;
    }
    /* the bytes of a bad fetch go through the same rule */
    void fetch_bad(int bytes) {
        CacheWrite w = config_cache_write_after_fetch(bytes == running, false, storable_all, copy == bytes, stamp == boots);
        if (w == CacheWrite::Store) { ++writes; copy = bytes; stamp = boots; }
        if (w == CacheWrite::StampBoot) { ++writes; stamp = boots; }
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
        Board b; b.fetch(71); b.reboot(); b.copy = 72; b.running = 71;   /* the copy says 72, the board runs 71 */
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
    printf(fails ? "config_cache: %d FAILED\n" : "config_cache: all pass\n", fails);
    return fails ? 1 : 0;
}
