/*
 * bus_mailbox.h — a per-namespace LATEST-VALUE COALESCING MAILBOX for the
 * display tier's inbound bus path.  [SPEC:CXC-EMBED-REACTIVE] DP-CIO-6.
 *
 * WHY THIS EXISTS (measured 2026-08-19).  bus_mqtt.cpp and bus_uart.cpp both
 * buffered inbound subscribed messages in a 16-deep FreeRTOS FIFO.  Only
 * `State` and `Heartbeat` messages ever reach that buffer (both transports
 * `return` before enqueue for every other type), so its contents are 100%
 * LAST-VALUE-WINS state — and yet a FIFO drops the 17th arrival in a frame
 * SILENTLY.  The sharp case is the RETAINED-MESSAGE FLOOD on (re)connect: a
 * device subscribed to > 16 namespaces receives them all in a burst before
 * the render loop's first drain, and everything past 16 is lost with only an
 * ESP_LOGW nobody reads in the field.
 *
 * THE STRUCTURE.  Because every buffered message is state, the right shape is
 * a fixed set of per-namespace slots, OVERWRITE-ON-ARRIVAL:
 *
 *   - post(ev): if a pending slot already holds this ns, OVERWRITE it (a
 *     newer throttle value replacing an older un-drained one is exactly the
 *     self-healing the render tier already relies on); else take a free slot;
 *     else — and only else — the structure is genuinely full: count a drop
 *     and return false.
 *   - poll(out): hand back one pending slot's value and free it.
 *
 * Occupancy is therefore bounded by the number of DISTINCT namespaces with a
 * pending update between two drains, which cannot exceed the device's
 * subscription width.  Size CAP to that width plus control-plane/heartbeat
 * headroom and the width-overflow that killed the FIFO cannot happen; the
 * `dropped()` path becomes a should-never-fire alarm rather than routine loss.
 *
 * ⛔ THIS CLASS IS PURE LOGIC AND HOLDS NO LOCK.  On target the FreeRTOS queue
 * WAS the synchronisation between the writer (esp-mqtt / uart rx task) and the
 * reader (render loop).  A map has none, so the TRANSPORT wraps post()/poll()
 * in a short critical section (a FreeRTOS mutex).  Keeping the lock OUT of
 * this header is deliberate: it is what lets the coalescing logic be exercised
 * directly on the host (bus_mailbox_selftest.cpp wraps it in a std::mutex and
 * hammers it from two threads to prove the same discipline).  The critical
 * section must stay TINY — a post()/poll() is a bounded scan of CAP slots plus
 * one BusEvent copy, and NOTHING (no parse, no publish, no log) runs inside it.
 *
 * Pure C++ (no ESP-IDF) so it host-compiles, same idiom as bus_wire_codes.h.
 */

#ifndef BUS_MAILBOX_H
#define BUS_MAILBOX_H

#include <cstddef>
#include <cstdint>
#include <cstring>

#include "bus_transport.h"   /* BusEvent */

/* The big-value slots of a mailbox (none by default: an empty type, no storage). */
template <int N, int S>
struct BusBigSlots {
    BusEventT<S> ev[N] = {};
    bool pending[N] = {};
};
template <int S>
struct BusBigSlots<0, S> {};

/* CAP regular slots, each holding an event whose `str` is STR bytes, plus NBIG big slots whose `str` is BIGSTR bytes
 * (bus_transport.h: a build that has ONE structured state to carry pays for a couple of big slots, not for every slot
 * to be big).  With NBIG = 0 (the default) BIGSTR must equal STR and the mailbox is the plain one.
 *
 * A transport builds its arrival in BusEventT<BIGSTR>, which is what post() takes.  A value whose text fits STR goes to
 * a regular slot (or, when every regular slot is taken, to a free big one); a longer value needs a big slot, and when
 * none is free it is a drop, counted.  A namespace is in at most one slot, so coalescing holds across both kinds.
 * poll() copies a slot out into the consumer's (larger or equal) event. */
template <int CAP, int STR = BUS_EVENT_STR_CAP, int NBIG = 0, int BIGSTR = STR>
class BusMailbox : private BusBigSlots<NBIG, BIGSTR> {     /* a base, not a member: with no big slots it takes no room */
    static_assert(NBIG > 0 || BIGSTR == STR, "without big slots the arrival type is the slot type");
    static_assert(BIGSTR >= STR, "a big slot is at least as big as a regular one");
public:
    typedef BusEventT<STR> Slot;
    typedef BusEventT<BIGSTR> Arrival;

    /* bytes of static storage this mailbox holds (the RAM the profile pays for this transport's settings) */
    static constexpr size_t storage_bytes() { return sizeof(BusMailbox<CAP, STR, NBIG, BIGSTR>); }

    /* Store an arrival, coalescing by namespace.  Returns true if it was
     * stored (either into this ns's existing pending slot or a fresh one);
     * false ONLY when no slot of the right kind is free for a DIFFERENT
     * pending namespace — a genuine structure-full drop, which is counted. */
    bool post(const Arrival& ev) {
        const bool small = NBIG == 0 || strnlen(ev.str, (size_t)BIGSTR) < (size_t)STR;   /* no big slots: every value is small */
        /* 1. Coalesce: a pending slot already holds this namespace.  The
         *    newer value wins — dropping the stale intermediate is correct
         *    for a state bus. */
        for (int i = 0; i < CAP; i++) {
            if (pending_[i] && strcmp(slot_[i].ns, ev.ns) == 0) {
                if (small) { bus_event_copy(&slot_[i], ev); return true; }
                int j = free_big();                    /* the value grew: it moves to a big slot */
                if (j < 0) { dropped_++; return false; }   /* (the old value stays, stale but whole) */
                store_big(j, ev);
                pending_[i] = false;
                pending_count_--;
                return true;
            }
        }
        if constexpr (NBIG > 0) {
            for (int j = 0; j < NBIG; j++) {
                if (big().pending[j] && strcmp(big().ev[j].ns, ev.ns) == 0) {
                    big().ev[j] = ev;                       /* stays big, whatever its size now */
                    return true;
                }
            }
        }
        /* 2. New namespace: a small value takes the first free regular slot, else a free big one; a large value a big one. */
        if (small) {
            for (int i = 0; i < CAP; i++) {
                if (!pending_[i]) {
                    bus_event_copy(&slot_[i], ev);
                    pending_[i] = true;
                    pending_count_++;
                    return true;
                }
            }
        }
        const int j = free_big();
        if (j >= 0) { store_big(j, ev); return true; }
        /* 3. Full of OTHER pending namespaces (or no big slot for a big value) — a real overflow. */
        dropped_++;
        return false;
    }

    /* Drain one pending slot into *out and free it; false when none pending.
     * Latest-value-wins means order among distinct namespaces is immaterial,
     * so a simple forward scan is sufficient (the render loop drains the whole
     * mailbox each frame). */
    template <int OUT>
    bool poll(BusEventT<OUT>* out) {
        for (int i = 0; i < CAP; i++) {
            if (pending_[i]) {
                bus_event_copy(out, slot_[i]);
                pending_[i] = false;
                pending_count_--;
                return true;
            }
        }
        if constexpr (NBIG > 0) {
            for (int j = 0; j < NBIG; j++) {
                if (big().pending[j]) {
                    bus_event_copy(out, big().ev[j]);
                    big().pending[j] = false;
                    pending_count_--;
                    return true;
                }
            }
        }
        return false;
    }

    /* Slots awaiting a drain.  Cheap (a maintained counter, no scan) because
     * the transport reads it per pass to drive the latency stamp. */
    size_t pending() const { return (size_t)pending_count_; }

    /* Cumulative genuine (structure-full) drops since boot.  The transport
     * publishes this, rate-limited, on `_device/<id>/bus_dropped`. */
    uint32_t dropped() const { return dropped_; }

    static constexpr int capacity() { return CAP; }
    static constexpr int big_capacity() { return NBIG; }

private:
    BusBigSlots<NBIG, BIGSTR>& big() { return *this; }
    const BusBigSlots<NBIG, BIGSTR>& big() const { return *this; }
    int free_big() const {
        if constexpr (NBIG > 0) {
            for (int j = 0; j < NBIG; j++) if (!big().pending[j]) return j;
        }
        return -1;
    }
    void store_big(int j, const Arrival& ev) {
        if constexpr (NBIG > 0) {
            big().ev[j] = ev;
            if (!big().pending[j]) { big().pending[j] = true; pending_count_++; }
        } else {
            (void)j; (void)ev;
        }
    }

    Slot slot_[CAP] = {};
    bool pending_[CAP] = {};
    int pending_count_ = 0;
    uint32_t dropped_ = 0;
};

#endif /* BUS_MAILBOX_H */
