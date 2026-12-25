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
 *                                          boot
 *   same as the running      not tried     holds them,      boot number only      the store confirmed them again: the age
 *                                          stamp older                            starts from this boot (StampBoot)
 *   same as the running      not tried     does not hold    the bytes (Store)     an earlier write failed
 *                                          them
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

#endif
