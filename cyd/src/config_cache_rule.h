/* config_cache_rule.h -- when the stored copy of the scene is written (the copy in flash that a board loads when its scene store is
 * away at boot, or that a `config: cached` board always loads).
 *
 * The copy is written only after a scene was built from the bytes, and only from bytes a store or the bus delivered just now.
 * Before, it was written as the bytes arrived.  Three faults followed:
 *   - bytes that do not build became the stored copy, and the next boot loaded a copy that does not build;
 *   - the stored copy was replaced by bytes that did not build while an older good scene kept running under the CACHED badge,
 *     so the badge showed the age of the bad bytes (written 0 boots ago) over a scene that may be months old;
 *   - that older good copy was gone, and a power cut then left the board without any scene.
 *
 * The copy also carries the boot number at which the store last confirmed it; the badge shows the boots since then.
 *
 *   bytes delivered          scene_build   copy before      copy after            why
 *   ----------------------   -----------   --------------   -------------------   ---------------------------------------
 *   other than the running   builds        any              the new bytes (Store) the board now runs them
 *   other than the running   fails         any              unchanged             a bad copy must never replace a good one
 *   same as the running      not tried     holds them,      unchanged             the boot number is already this boot's:
 *                                          stamped this                           there is nothing new to record
 *                                          boot, no write
 *                                          failed since
 *   same as the running      not tried     holds them,      boot number only      the store confirmed them again: the age
 *                                          stamp older                            starts from this boot (StampBoot)
 *   same as the running      not tried     does not hold    the bytes (Store)     an earlier write failed
 *                                          them
 *   same as the running      not tried     stamped this     taken as "holds" only an earlier write failed in this boot: length
 *                                          boot, but a      if the bytes compare  and hash cannot be trusted; the next poll
 *                                          write failed     equal (then as the    compares the bytes (CacheTrust below)
 *                                          since            rows above), else
 *                                                           the bytes (Store)
 *   too big or empty         builds        any              unchanged             the copy has a size limit; it keeps the
 *                                                                                 older scene
 *
 * The same rule holds on the http path and on the bus path, at boot and while running.  A scene loaded from the stored copy
 * (a fallback at boot, or `config: cached`) writes nothing: it is the copy.  After a fetch that failed or an empty answer the
 * copy is not looked at.
 *
 * What is written, and why the rule is this one.  The copy is only ever a scene that built, so a boot that loads it gets a scene.
 * The boot number keeps the badge's age true.  The first fetch of each boot finds nothing running, so its bytes go through Store
 * whether or not they changed; NVS skips a write whose value equals the stored one, so a boot whose scene did not change costs
 * one physical write (the boot number) and a poll with the same bytes writes nothing.  The whole scene reaches the flash only
 * when it is a different scene.
 *
 * When a write of the copy fails.  A stored copy is trusted by its length and hash alone only after a write of it succeeded, or a
 * byte compare of it succeeded, in this boot.  When a write fails (config_cache_store returns false: the blob, the hash, the
 * boot number or the commit) a flag in RAM, CacheTrust::unsure, is set.  While it is set, the next poll that finds the same
 * length and hash compares the bytes, even if the boot number says this boot.  The flag is cleared by a successful Store (the
 * copy is then these bytes, whole) or by a byte compare that finds them equal.
 *   - A write that stopped half way leaves the blob new and the hash old (length or hash then differ, or the bytes compare equal:
 *     no harm), or the blob old (the compare finds the difference and the bytes are written again), or the blob and the hash new
 *     with the boot number old (the compare finds them equal, and only the number is written).
 *   - A failed write of the boot number alone (StampBoot) needs no flag: the number stays old, so the copy is still not stamped
 *     this boot and the next poll compares anyway.
 *   - A failure that repeats at every poll costs one read of the copy into a heap buffer (only when length and hash match) and one
 *     failed write per poll, and the write's own warning line; nothing more is logged.  A success ends it: the next polls
 *     compare nothing.
 *   - After a failure, a different scene that builds is stored as always, and its success clears the flag; bytes that do not
 *     build leave the flag as it was.
 *   - The flag is not kept over a reboot: the boot number then differs, so the first poll compares anyway.
 *
 * `holds_bytes` means the copy holds these very bytes: same length, same hash and, when the copy is about to be confirmed again,
 * a byte-for-byte compare.  `holds_bytes` and `stamped_this_boot` are read only for the bytes the board already runs.  For other
 * bytes that build the copy is always replaced. */
#ifndef CONFIG_CACHE_RULE_H
#define CONFIG_CACHE_RULE_H
#include <stdint.h>

enum class CacheWrite : uint8_t {
    None,        /* leave the stored copy alone */
    Store,       /* write the bytes (and the boot number) */
    StampBoot,   /* write the boot number only */
};

/* same_bytes: the delivered bytes are the bytes of the scene that runs.  builds: scene_build made a scene from them (only asked
 * when same_bytes is false).  storable: not empty and not over the copy's size limit. */
inline CacheWrite config_cache_write_after_fetch(bool same_bytes, bool builds, bool storable, bool holds_bytes,
                                                 bool stamped_this_boot) {
    if (!storable) return CacheWrite::None;
    if (!same_bytes) return builds ? CacheWrite::Store : CacheWrite::None;
    if (!holds_bytes) return CacheWrite::Store;
    return stamped_this_boot ? CacheWrite::None : CacheWrite::StampBoot;
}

/* The flag.  `unsure`: a write of the copy failed in this boot and no store or compare has succeeded since. */
struct CacheTrust {
    bool unsure = false;
    /* the bytes must be compared before the copy is taken for the running scene's bytes (length and hash already match) */
    bool compare_needed(bool stamped_this_boot) const { return !stamped_this_boot || unsure; }
    void compared(bool equal) { if (equal) unsure = false; }          /* a compare that found them equal */
    void stored(bool ok) { unsure = !ok; }                            /* config_cache_store: the whole copy written, or not */
};

#endif
