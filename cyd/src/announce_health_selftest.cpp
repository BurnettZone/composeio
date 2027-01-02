/* Host test of ann_health_changed (env native_announce_health): the on-change test of the self-announcement. */
#include "announce_pack.h"
#include <cstdio>
#include <cstdint>
static int fails = 0;
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++fails; } } while (0)
int main() {
    const uint32_t base = ann_pack_health(1900u * 1024u, 1, 0, kAnnFlagSceneLoaded | kAnnFlagConnected | kAnnFlagNetworkUp);
    CHECK(!ann_health_changed(base, base));
    /* a few KB of heap, up or down: not a change (a picture decoded, a packet buffered) */
    CHECK(!ann_health_changed(base, ann_pack_health(1901u * 1024u, 1, 0, kAnnFlagSceneLoaded | kAnnFlagConnected | kAnnFlagNetworkUp)));
    CHECK(!ann_health_changed(base, ann_pack_health(1850u * 1024u, 1, 0, kAnnFlagSceneLoaded | kAnnFlagConnected | kAnnFlagNetworkUp)));
    CHECK(!ann_health_changed(base, ann_pack_health(1837u * 1024u, 1, 0, kAnnFlagSceneLoaded | kAnnFlagConnected | kAnnFlagNetworkUp)));  /* 63 KB */
    /* a collapse or a jump of 64 KB or more: a change, both ways */
    CHECK(ann_health_changed(base, ann_pack_health(1836u * 1024u, 1, 0, kAnnFlagSceneLoaded | kAnnFlagConnected | kAnnFlagNetworkUp)));
    CHECK(ann_health_changed(base, ann_pack_health(40u * 1024u, 1, 0, kAnnFlagSceneLoaded | kAnnFlagConnected | kAnnFlagNetworkUp)));
    CHECK(ann_health_changed(ann_pack_health(40u * 1024u, 1, 0, 0x0D), ann_pack_health(1900u * 1024u, 1, 0, 0x0D)));
    /* any flag, the reset reason or the link health: always a change, with the same heap */
    CHECK(ann_health_changed(base, ann_pack_health(1900u * 1024u, 1, 0, kAnnFlagSceneLoaded | kAnnFlagNetworkUp)));   /* bus dropped */
    CHECK(ann_health_changed(base, ann_pack_health(1900u * 1024u, 1, 0, kAnnFlagSceneLoaded | kAnnFlagConnected | kAnnFlagNetworkUp | kAnnFlagConfigStale)));
    CHECK(ann_health_changed(base, ann_pack_health(1900u * 1024u, 3, 0, kAnnFlagSceneLoaded | kAnnFlagConnected | kAnnFlagNetworkUp)));
    CHECK(ann_health_changed(base, ann_pack_health(1900u * 1024u, 1, 2, kAnnFlagSceneLoaded | kAnnFlagConnected | kAnnFlagNetworkUp)));
    /* the step is a parameter */
    CHECK(ann_health_changed(base, ann_pack_health(1895u * 1024u, 1, 0, kAnnFlagSceneLoaded | kAnnFlagConnected | kAnnFlagNetworkUp), 5));
    /* a board without PSRAM, small heap: 64 KB is most of it, the old 1 KB test would have fired on every pass */
    CHECK(!ann_health_changed(ann_pack_health(39u * 1024u, 1, 0, 0x0D), ann_pack_health(38u * 1024u, 1, 0, 0x0D)));
    printf(fails ? "announce_health: %d FAILED\n" : "announce_health: all pass\n", fails);
    return fails ? 1 : 0;
}
