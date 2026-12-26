/*
 * bus_ack.h -- the acknowledgement a board publishes on its status name is always a whole text, and a true one.
 *
 * Three commands answer on the status name: a bus binding, a transport choice and a config source choice.  Each
 * answer used to echo what the operator sent ("transport=<name> next boot") through snprintf into a 64 to 128 byte
 * buffer.  When the name was long, snprintf cut the answer: the operator got a shorter text than the one the board
 * meant, sometimes without its verdict.
 *
 * The rule here: an acknowledgement is built whole or not at all.  The room of one is kBusAckRoom text bytes (and
 * the buffer's own size), the smallest a receiver of text keeps (the UART bridge reads 95).  When the echo makes it
 * longer than that, the echo is not shown; the answer keeps its fixed words and says how long the name was:
 *
 *     transport=mqtt next boot                                 the name fits: shown
 *     transport (name of 120 bytes) REFUSED                    the name does not fit: its length instead
 *
 * Both are whole and true.  A name that is refused for its length is never echoed cut.
 *
 * A classic CAN frame carries 7 text bytes.  No acknowledgement fits one (the shortest, "REFUSED", has no subject),
 * and the CAN sender refuses a text over 7 bytes and counts it (bus_can.cpp), as it does for every other text.
 *
 * Pure C++ (no ESP-IDF), run by native_bus_ack.
 */
#ifndef BUS_ACK_H
#define BUS_ACK_H

#include <cstddef>
#include <cstdio>
#include <cstring>

/* The text bytes an acknowledgement may carry: what the smallest receiver of text keeps. */
static constexpr size_t kBusAckRoom = 95;

/* The room of an acknowledgement in a buffer of `cap` bytes (terminator included). */
inline size_t bus_ack_room(size_t cap) {
    if (cap == 0) return 0;
    return cap - 1 < kBusAckRoom ? cap - 1 : kBusAckRoom;
}

/* true when snprintf's result n is a whole acknowledgement in a buffer of `cap` bytes */
inline bool bus_ack_whole(int n, size_t cap) { return n >= 0 && (size_t)n <= bus_ack_room(cap); }

/*
 * "<noun><sep><echo><tail>", or, when that is longer than the room (or there is no echo to show),
 * "<noun> (name of <echo_len> bytes)<tail>".  `echo_len` is the length of the name that was sent, whole, also when
 * `echo` is null.  Returns the length written.  When even the second form does not fit the buffer, nothing is
 * written (out[0] is 0) and the result is 0: the caller publishes nothing rather than a cut text.
 */
inline size_t bus_ack_echo(char* out, size_t cap, const char* noun, const char* sep, const char* echo,
                           size_t echo_len, const char* tail) {
    if (!out || cap == 0) return 0;
    out[0] = '\0';
    if (!noun) noun = "";
    if (!sep) sep = "";
    if (!tail) tail = "";
    if (echo && strlen(echo) == echo_len) {
        const int n = snprintf(out, cap, "%s%s%s%s", noun, sep, echo, tail);
        if (bus_ack_whole(n, cap)) return (size_t)n;
    }
    const int n = snprintf(out, cap, "%s (name of %lu bytes)%s", noun, (unsigned long)echo_len, tail);
    if (bus_ack_whole(n, cap)) return (size_t)n;
    out[0] = '\0';
    return 0;
}

/* The answer to a "choose one of the known names" command (transport, config source): `ok` is the verdict,
 * `bad_key` says a key of the command was not known and was ignored. */
inline size_t bus_ack_selected(char* out, size_t cap, const char* label, const char* echo, size_t echo_len, bool ok,
                               bool bad_key) {
    char tail[48];
    snprintf(tail, sizeof(tail), "%s%s", ok ? " next boot" : " REFUSED", bad_key ? " (UNKNOWN KEY IGNORED)" : "");
    return bus_ack_echo(out, cap, label, "=", echo, echo_len, tail);
}

#endif /* BUS_ACK_H */
