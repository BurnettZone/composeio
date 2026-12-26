/*
 * announce_pack.h — DEVICE SELF-ANNOUNCEMENT, the wire-visible math.
 * [SPEC:CXC-BOARD-HW] [BP-TYPE-CODES] — workstream 0.2 of
 * docs/PLAN-fleet-baseline-and-bus-native.md.
 *
 * A ComposeBus that cannot be polled for what is on it is a bus you have to
 * visit with a screwdriver.  A 25 s census of `composeio/#` on 2026-08-12
 * found ZERO `_device/*` namespaces: nothing announced itself, nothing said
 * what firmware it ran, and nothing distinguished "offline" from "idle".
 * This header is the encoding half of the fix.
 *
 * ANNOUNCEMENT IS PERIODIC, NOT ON-CHANGE, and that is the load-bearing
 * choice.  A MISSING publication is itself the fault report.  A query cannot
 * provide that: silence in response to a query is ambiguous between "the
 * device is absent" and "the device did not hear me".  Same argument that
 * made the CAN bridge's 5 s table publication periodic.
 *
 * THE WIRE CARRIES FINGERPRINTS; THE TOOLING RESOLVES THEM.  A classic CAN
 * frame is EIGHT data bytes, so "Aug 13 2026 21:41:02" cannot go on the wire.
 * Each field is its own namespace and each is sized to fit one frame.  The
 * build system emits a fingerprint -> build-string map (cyd/tools/
 * gen_build_stamp.py -> cyd/build_fingerprints.json) so `composeio fleet` can
 * print the human string without the wire ever carrying it.
 *
 * WHY THIS FILE IS SEPARATE FROM announce.cpp.  Everything here is PURE C++
 * (no ESP-IDF) and is the SECOND implementation of a table whose first
 * implementation is python/composeio/device_announce.py.  Two copies of a
 * table is exactly the shape that produced the [BP-TYPE-CODES] defect (three
 * forks of the message-type map, each ending in `.get(t, 0)`), so drift is a
 * FAILING TEST rather than a mystery in a fleet report:
 * cyd/test/device_announce_generated.h is generated FROM the Python module by
 * python/scripts/gen_device_announce_header.py, and [env:native_announce]
 * compares the two field-for-field in both directions.
 *
 * ---------------------------------------------------------------------------
 * THE NAMESPACES
 * ---------------------------------------------------------------------------
 *   _device/<id>/heartbeat   uptime seconds     PRESENCE is the liveness signal
 *   _device/<id>/build       32-bit fingerprint CRC-32 of "<env> <date> <time>"
 *   _device/<id>/transport   8-bit  substrate + whether default or NVS
 *   _device/<id>/scene       16-bit content hash of the running scene, 0=none
 *   _device/<id>/health      32-bit heap KB | reset reason | link | flags
 *
 * Poll: `_device/broadcast/announce` (any truthy value) makes EVERY device
 * republish its full set immediately; `_device/<id>/announce` polls one.
 *
 * ---------------------------------------------------------------------------
 * HOW A 32-BIT WORD RIDES THE WIRE, ON EACH SUBSTRATE
 * ---------------------------------------------------------------------------
 * `build` and `health` are 32-bit words.  They are never sent as a float: a float32 has a 24-bit mantissa, so
 * 0xDEADBEEF does not round-trip, and MQTT's "%g" turned 4294967295 into "4.29497e+09".  A build fingerprint that is
 * silently mangled reports a DIFFERENT build, which is the one question the reflash campaign asks it.  Two exact
 * forms exist, and the substrate's room for a text chooses between them (ann_word_form below):
 *
 *   - as TEXT, 8 lowercase hexadecimal digits: on MQTT (a JSON string) and on UART (a length-prefixed string, 9
 *     bytes).  Readable in a console log.
 *   - as a NUMBER, a tagged int32 (the value tag 0xFE of bus_frame.h, then 4 bytes little-endian: 5 bytes): on a
 *     classic CAN frame, whose text room is 7 bytes, so the 8 digits do not fit.  Until this form existed a CAN
 *     board's build and health words were refused by the sender and never went out at all.  The word is the 32 bits
 *     of the int32: a word with its top bit set is a NEGATIVE int32 on the wire (0xDEADBEEF is -559038737), and a
 *     reader takes the same 32 bits back.
 *
 * A reader needs no guess to tell the two forms apart: the wire carries the type.  A text arrives as a string, a
 * tagged int32 as an integer, and device_announce.decode_word reads a string as hex digits and an integer as the
 * 32 bits of the word (a negative one included).  A float is refused, as it always was.  The 16-bit scene hash is 4
 * digits, 5 bytes as a text, and fits a CAN frame as text: it is not changed.
 */

#ifndef ANNOUNCE_PACK_H
#define ANNOUNCE_PACK_H

#include <cstddef>
#include <cstdint>
#include <cstring>

/* ------------------------------------------------------------------ */
/* transport (u8) — WHICH substrate, and WHERE the choice came from    */
/* ------------------------------------------------------------------ */
/*
 * bit 7      1 = the selection came from NVS, 0 = the compiled default
 * bits 6..4  reserved (0)
 * bits 3..0  substrate code
 *
 * The SOURCE bit is not decoration.  "This board is on UART" and "somebody
 * told this board to be on UART and it remembered" are different facts, and
 * the second one is what a reflash campaign has to reconcile: a device whose
 * NVS says `can` after being flashed with a `mqtt` default is not running the
 * build you think it is running.  One bit, and the fleet report can say so.
 */
static constexpr uint8_t kAnnTransportNvsBit = 0x80;
static constexpr uint8_t kAnnTransportCodeMask = 0x0F;

enum : uint8_t {
    /* 0 is UNKNOWN, never "mqtt".  A MisconfiguredTransport (an NVS key this
     * build does not know) carries nothing on any substrate, and reporting it
     * as the default would be a device lying about its own configuration —
     * the exact defect bus_transport_select.cpp's rule 1 exists to prevent. */
    kAnnTransportUnknown = 0,
    kAnnTransportMqtt    = 1,
    kAnnTransportUart    = 2,
    kAnnTransportCan     = 3,
};

/* name -> code.  0 (unknown) for anything this build does not know, which is
 * the honest answer for "MISCONFIGURED". */
inline uint8_t ann_transport_code_for_name(const char* name) {
    if (!name) return kAnnTransportUnknown;
    if (strcmp(name, "mqtt") == 0) return kAnnTransportMqtt;
    if (strcmp(name, "uart") == 0) return kAnnTransportUart;
    if (strcmp(name, "can") == 0)  return kAnnTransportCan;
    return kAnnTransportUnknown;
}

inline const char* ann_transport_name_for_code(uint8_t code) {
    switch (code & kAnnTransportCodeMask) {
        case kAnnTransportMqtt: return "mqtt";
        case kAnnTransportUart: return "uart";
        case kAnnTransportCan:  return "can";
        default:                return "unknown";
    }
}

inline uint8_t ann_pack_transport(uint8_t substrate_code, bool from_nvs) {
    uint8_t v = (uint8_t)(substrate_code & kAnnTransportCodeMask);
    if (from_nvs) v = (uint8_t)(v | kAnnTransportNvsBit);
    return v;
}

inline uint8_t ann_transport_substrate(uint8_t packed) {
    return (uint8_t)(packed & kAnnTransportCodeMask);
}
inline bool ann_transport_from_nvs(uint8_t packed) {
    return (packed & kAnnTransportNvsBit) != 0;
}

/* ------------------------------------------------------------------ */
/* link health — the ONE generic fact every substrate can be asked for */
/* ------------------------------------------------------------------ */
/*
 * [SPEC:CXC-BOARD-HW] H2a.  The TWAI instrument on the C3 bring-up node
 * (can_bringup_main.cpp) publishes six controller-specific counters.  Those
 * stay where they are — they are TWAI's, and a UART has no TEC.  What is
 * GENERIC is the five-state summary below, and folding only that into
 * `_device/<id>/health` is what keeps the health word substrate-independent.
 *
 * UNKNOWN IS 0 AND IS NOT "HEALTHY".  This is the whole lesson of H2: a
 * bus-off ESP32 reported CONNECTED forever because `connected()` returned
 * `s_started`.  "What would this instrument show if the thing were broken?"
 * — the same.  It was not an instrument.  So a substrate with no error model
 * answers Unknown, the fleet report prints "—", and nobody reads a dash as a
 * clean bill of health.
 */
enum : uint8_t {
    kAnnLinkUnknown    = 0,   /* this substrate has NO error model           */
    kAnnLinkOk         = 1,
    kAnnLinkWarning    = 2,   /* error counters climbing (CAN: >= 96)        */
    kAnnLinkDegraded   = 3,   /* error-passive / retrying                    */
    kAnnLinkDown       = 4,   /* bus-off / broker unreachable / port closed  */
    kAnnLinkStopped    = 5,   /* never started                               */
    kAnnLinkRecovering = 6,
};

inline const char* ann_link_health_name(uint8_t v) {
    switch (v) {
        case kAnnLinkOk:         return "ok";
        case kAnnLinkWarning:    return "warning";
        case kAnnLinkDegraded:   return "degraded";
        case kAnnLinkDown:       return "down";
        case kAnnLinkStopped:    return "stopped";
        case kAnnLinkRecovering: return "recovering";
        default:                 return "unknown";
    }
}

/* ------------------------------------------------------------------ */
/* health (u32)                                                        */
/* ------------------------------------------------------------------ */
/*
 * bits 31..16  free heap KB, SATURATING at 0xFFFF (64 MB — no ESP32 in this
 *              fleet has that, so saturation is unreachable rather than
 *              merely unlikely; it exists so the field can never wrap and
 *              report a starving board as a roomy one)
 * bits 15..12  reset reason — esp_reset_reason_t verbatim.  IDF allocates
 *              0..15 (UNKNOWN..CPU_LOCKUP), which is exactly four bits.
 *              A value above 15 saturates rather than aliasing onto a
 *              different reason.
 * bits 11..8   link health (above)
 * bits  7..0   flags
 *
 * WHY RESET REASON IS IN THE PERIODIC ANNOUNCEMENT.  A board that panics and
 * reboots every 40 s presents, from the bus, as a board with a small uptime —
 * which is indistinguishable from a board somebody just power-cycled.  The
 * reason byte separates them without anybody attaching a serial cable.
 */
static constexpr int kAnnHealthHeapShift = 16;
static constexpr int kAnnHealthResetShift = 12;
static constexpr int kAnnHealthLinkShift = 8;

enum : uint8_t {
    kAnnFlagSceneLoaded  = 0x01,  /* a scene is built and rendering          */
    kAnnFlagConfigStale  = 0x02,  /* rendering the CACHED scene (unknown age)*/
    kAnnFlagConnected    = 0x04,  /* what BusTransport::connected() claims   */
    kAnnFlagNetworkUp    = 0x08,  /* the radio came up (so /capture.bmp lives)*/
    kAnnFlagLinkErrors   = 0x10,  /* substrate reports non-zero error counters*/
    kAnnFlagListenOnly   = 0x20,  /* receive-only substrate (a WORKAROUND)   */
    /* 0x40, 0x80 reserved — do NOT reuse without regenerating the Python
     * table; a flag that means two things is worse than a missing flag. */
};

inline uint32_t ann_pack_health(uint32_t free_heap_bytes, uint8_t reset_reason,
                                uint8_t link_health, uint8_t flags) {
    uint32_t kb = free_heap_bytes / 1024u;
    if (kb > 0xFFFFu) kb = 0xFFFFu;
    uint32_t rr = reset_reason > 15u ? 15u : reset_reason;
    uint32_t lh = link_health > 15u ? 15u : link_health;
    return (kb << kAnnHealthHeapShift) | (rr << kAnnHealthResetShift) |
           (lh << kAnnHealthLinkShift) | (uint32_t)flags;
}

/* Has the health changed enough to be announced NOW (outside the 60 s round)?  Any change of the flags, the reset reason or
 * the link health is; the free heap only when it moved by heap_step_kb or more.  The heap figure counts PSRAM on a board that
 * has it and moves by a few KB every time a picture is decoded or a packet buffered: announcing every 1 KB made the render
 * loop publish three states on every pass (each publish waits for the MQTT client).  The exact figure still goes
 * out with every round of 60 s and with every announcement.  The step is fixed, not scaled to the total heap: on a board with no
 * PSRAM a drop of less than 64 KB (say 100 KB down to 40 KB) waits for the next round of 60 s. */
inline bool ann_health_changed(uint32_t last, uint32_t now, uint32_t heap_step_kb = 64u) {
    if ((last & 0xFFFFu) != (now & 0xFFFFu)) return true;
    const uint32_t a = (last >> kAnnHealthHeapShift) & 0xFFFFu, b = (now >> kAnnHealthHeapShift) & 0xFFFFu;
    return (a > b ? a - b : b - a) >= heap_step_kb;
}

inline uint16_t ann_health_heap_kb(uint32_t h) {
    return (uint16_t)((h >> kAnnHealthHeapShift) & 0xFFFFu);
}
inline uint8_t ann_health_reset_reason(uint32_t h) {
    return (uint8_t)((h >> kAnnHealthResetShift) & 0x0Fu);
}
inline uint8_t ann_health_link(uint32_t h) {
    return (uint8_t)((h >> kAnnHealthLinkShift) & 0x0Fu);
}
inline uint8_t ann_health_flags(uint32_t h) { return (uint8_t)(h & 0xFFu); }

/* ------------------------------------------------------------------ */
/* hex rendering — see the ⚠ block at the top of this file             */
/* ------------------------------------------------------------------ */
/*
 * LOWERCASE, ZERO-PADDED, no `0x`.  Lowercase because that is what
 * `"%08x"` gives on both tiers and because a fleet report that mixes cases
 * makes a string comparison a trap; zero-padded because the width is how a
 * reader tells a 16-bit scene hash from a 32-bit build fingerprint at a
 * glance.  `out` must have room for digits + 1.
 */
inline void ann_hex32(uint32_t v, char* out) {
    static const char* d = "0123456789abcdef";
    for (int i = 7; i >= 0; i--) { out[i] = d[v & 0xF]; v >>= 4; }
    out[8] = '\0';
}

inline void ann_hex16(uint16_t v, char* out) {
    static const char* d = "0123456789abcdef";
    for (int i = 3; i >= 0; i--) { out[i] = d[v & 0xF]; v >>= 4; }
    out[4] = '\0';
}

/* ------------------------------------------------------------------ */
/* the form of a 32-bit word on a substrate                            */
/* ------------------------------------------------------------------ */
/*
 * `text_room` is what BusTransport::text_room() says: the longest text one frame carries.  The 8 hexadecimal digits
 * go as text when they fit, and as a tagged int32 when they do not.  Only a classic CAN frame (room 7) takes the
 * second form today.
 */
enum class AnnWordForm : uint8_t { HexText, Int32 };
static constexpr size_t kAnnWordHexDigits = 8;
inline AnnWordForm ann_word_form(size_t text_room) {
    return text_room >= kAnnWordHexDigits ? AnnWordForm::HexText : AnnWordForm::Int32;
}

/* The 32 bits of a word as an int32 (the value on the wire is signed): 0x80000000 and up are negative. */
inline int32_t ann_word_as_int32(uint32_t v) {
    int32_t r;
    memcpy(&r, &v, sizeof(r));
    return r;
}

/* ------------------------------------------------------------------ */
/* cadence                                                             */
/* ------------------------------------------------------------------ */
/*
 * heartbeat every 5 s; the full set every 60 s AND on change.  For ten
 * devices that is trivial on MQTT and ~0.7 frames/s on a 500 kbit segment.
 *
 * The full-set interval is deliberately 12x the heartbeat rather than, say,
 * 6x: `build`, `transport` and `scene` change only at a reflash, a bus
 * command or a scene swap, and all three are published ON CHANGE anyway, so
 * the periodic republication is a REFRESH for late subscribers (nothing here
 * is retained on MQTT — see bus_mqtt.cpp, retain flag 0), not the mechanism.
 */
static constexpr uint32_t kAnnHeartbeatIntervalMs = 5000;
static constexpr uint32_t kAnnFullIntervalMs = 60000;

#endif /* ANNOUNCE_PACK_H */
