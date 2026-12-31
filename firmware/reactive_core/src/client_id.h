/*
 * client_id.h -- the MQTT client id of an embedded controller, built from its
 * WHOLE 48-bit MAC.  PURE C++ (no Arduino, no ESP-IDF), host-tested by
 * hosttest/client_id_tests.cpp.
 *
 * ESP.getEfuseMac() returns the MAC with its FIRST printed byte in the LOWEST
 * byte of the 64-bit value.  The old ids took `mac & 0xFFFF`: those 16 bits are
 * the first two printed bytes, the vendor part, so boards of one vendor block
 * got one id and took over each other's MQTT session.  In controller_main.cpp
 * and main.cpp, which compare a message's `src` with their id, a board also
 * dropped the other's messages as its own echo; the fingerprint program does
 * not compare `src`.  This builds the id from all six bytes, in the printed
 * order, 12 lower-case hex digits.  It checks its own sizes only: each caller
 * checks at build time (static_assert) that its buffer holds its prefix, the
 * 12 digits and the end; the tests here check this function on test buffers.
 */
#pragma once

#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstring>

/* Longest id, in bytes, not counting the end of string. */
static const size_t CLIENT_ID_MAX_LEN = 31;

/* Writes prefix + the 12 hex digits of `efuse_mac` into out[0..cap).
 * Returns true and ends the string.  Returns false when out is null, cap is 0,
 * prefix is null, or the id would be over CLIENT_ID_MAX_LEN or would not fit
 * in cap with its end: an id is never cut.  A refusal writes NOTHING: out is
 * left exactly as it was, every byte, so a caller that passes a buffer holding
 * a default keeps that default.  All checks come before the first write. */
inline bool client_id_build(char* out, size_t cap, const char* prefix, uint64_t efuse_mac) {
    if (out == nullptr || cap == 0) return false;
    if (prefix == nullptr) return false;
    const size_t plen = strlen(prefix);
    const size_t total = plen + 12;
    if (total > CLIENT_ID_MAX_LEN || total + 1 > cap) return false;
    memcpy(out, prefix, plen);
    for (int i = 0; i < 6; ++i) {
        const unsigned b = (unsigned)((efuse_mac >> (8 * i)) & 0xFF);  /* printed byte i */
        snprintf(out + plen + 2 * i, 3, "%02x", b);
    }
    out[total] = '\0';
    return true;
}
