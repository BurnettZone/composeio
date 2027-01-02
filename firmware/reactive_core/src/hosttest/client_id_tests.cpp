/*
 * client_id_tests.cpp -- host tests for client_id.h: the MQTT client id built
 * from the WHOLE MAC.  Own counters, folded into host_test_main.
 *
 * Every MAC here is made up, from the documentation range 00:00:5E:00:53:xx
 * (RFC 7042).  A board value is built the way ESP.getEfuseMac() returns it:
 * the FIRST printed byte in the LOWEST byte.  The expected strings are written
 * out by hand, not computed by the code under test.
 */
#include "../client_id.h"
#include "../state_json.h"

#include <cstdio>
#include <cstring>
#include <string>
#include <cstdint>

static int ci_checks = 0;
static int ci_fail = 0;

#define ICHECK(cond, msg) do {                                              \
    ci_checks++;                                                            \
    if (!(cond)) { ci_fail++; printf("FAIL [client_id] %s (line %d)\n", msg, __LINE__); } \
} while (0)

/* The efuse value of the printed MAC b[0]:b[1]:...:b[5]: b[0] in the lowest byte. */
static uint64_t efuse_of(const uint8_t b[6]) {
    uint64_t v = 0;
    for (int i = 5; i >= 0; --i) v = (v << 8) | b[i];
    return v;
}

static std::string id_of(const char* prefix, const uint8_t b[6], size_t cap = 32) {
    char buf[64];
    memset(buf, 'X', sizeof buf);
    if (!client_id_build(buf, cap, prefix, efuse_of(b))) return "<refused>";
    return std::string(buf);
}

int state_json_tests(int* out_checks);   /* hosttest/state_json_tests.cpp, run from here */

int client_id_tests(int* out_checks) {
    const uint8_t mA[6] = {0x00, 0x00, 0x5E, 0x00, 0x53, 0xA1};
    const uint8_t mB[6] = {0x00, 0x00, 0x5E, 0x00, 0x53, 0xA2};  /* last byte only differs */
    const uint8_t mC[6] = {0x00, 0x00, 0x5E, 0x00, 0x53, 0xFF};
    const uint8_t mD[6] = {0x00, 0x00, 0x5E, 0x00, 0x53, 0x0B};  /* digit below 0x10 keeps 2 digits */

    /* 1. exact strings: byte order and width */
    ICHECK(id_of("cio-ctrl-", mA) == "cio-ctrl-00005e0053a1", "ctrl id of 00:00:5E:00:53:A1 is the printed MAC, first byte first");
    ICHECK(id_of("cio-react-", mA) == "cio-react-00005e0053a1", "react id likewise");
    ICHECK(id_of("cio-fp-s3-", mA) == "cio-fp-s3-00005e0053a1", "fingerprint id likewise");
    ICHECK(id_of("cio-ctrl-", mC) == "cio-ctrl-00005e0053ff", "digits are lower case and not dropped");
    ICHECK(id_of("cio-ctrl-", mD) == "cio-ctrl-00005e00530b", "a byte under 0x10 keeps two digits");
    {   /* raw efuse value, written by hand: bytes 00 00 5E 00 53 A1, lowest first */
        char buf[32];
        ICHECK(client_id_build(buf, sizeof buf, "cio-ctrl-", 0xA153005E0000ULL) && std::string(buf) == "cio-ctrl-00005e0053a1",
               "the efuse value 0xA153005E0000 (first byte lowest) gives the printed order");
    }

    /* 2. two MACs that differ only in the last byte get different ids */
    ICHECK(id_of("cio-ctrl-", mA) != id_of("cio-ctrl-", mB), "ids differ when only the last byte differs");
    ICHECK(id_of("cio-react-", mA) != id_of("cio-react-", mB), "react ids differ likewise");
    ICHECK(id_of("cio-ctrl-", mB) == "cio-ctrl-00005e0053a2", "the second id is exact");
    /* a pair that differs in each single byte */
    for (int k = 0; k < 6; ++k) {
        uint8_t m[6]; memcpy(m, mA, 6); m[k] ^= 0x5A;
        ICHECK(id_of("cio-ctrl-", m) != id_of("cio-ctrl-", mA), "a change in any one byte changes the id");
    }

    /* 3. the length limit: 31 bytes pass, 32 refused */
    ICHECK(CLIENT_ID_MAX_LEN == 31, "the limit is 31 bytes");
    ICHECK(id_of("123456789-123456789", mA, 64).size() == 31, "a 19-byte prefix gives 31 bytes: accepted");
    ICHECK(id_of("123456789-123456789-", mA, 64) == "<refused>", "a 20-byte prefix gives 32 bytes: refused even with room");
    ICHECK(id_of("cio-ctrl-", mA, 64).size() == 21, "cio-ctrl- gives 21 bytes");
    ICHECK(id_of("cio-react-", mA, 64).size() == 22, "cio-react- gives 22 bytes");
    ICHECK(id_of("cio-fp-s3-", mA, 64).size() == 22, "cio-fp-s3- gives 22 bytes");

    /* 4. the buffers the firmware has: 24 (moduleId, two files) and 32 (fingerprint) */
    ICHECK(id_of("cio-ctrl-", mA, 24) == "cio-ctrl-00005e0053a1", "fits the 24-byte moduleId");
    ICHECK(id_of("cio-react-", mA, 24) == "cio-react-00005e0053a1", "react fits the 24-byte moduleId");
    ICHECK(id_of("cio-fp-s3-", mA, 32) == "cio-fp-s3-00005e0053a1", "fits the 32-byte clientId");

    /* 5. a buffer too small is refused, not cut; the buffer is then left as it was */
    {
        char buf[22];
        memset(buf, 'X', sizeof buf);
        ICHECK(!client_id_build(buf, 21, "cio-ctrl-", efuse_of(mA)), "21 bytes: the id needs 21 and the end: refused");
        ICHECK(memcmp(buf, "XXXXXXXXXXXXXXXXXXXXXX", 22) == 0, "a refused id leaves every byte as it was, never a cut id");
        ICHECK(client_id_build(buf, 22, "cio-ctrl-", efuse_of(mA)) && std::string(buf) == "cio-ctrl-00005e0053a1",
               "22 bytes: exactly enough");
        ICHECK(buf[21] == '\0', "the end of string is written");
        memset(buf, 'X', sizeof buf);
        ICHECK(!client_id_build(buf, 12, "cio-ctrl-", efuse_of(mA)) && memcmp(buf, "XXXXXXXXXXXXXXXXXXXXXX", 22) == 0, "12 bytes: refused, buffer untouched");
        ICHECK(!client_id_build(buf, 0, "cio-ctrl-", efuse_of(mA)), "0 bytes: refused");
        char guard[24];
        memset(guard, 'G', sizeof guard);
        client_id_build(guard, 21, "cio-react-", efuse_of(mA));
        ICHECK(guard[21] == 'G' && guard[22] == 'G' && guard[23] == 'G', "no byte past cap is written");
        ICHECK(!client_id_build(nullptr, 24, "cio-ctrl-", efuse_of(mA)), "a null buffer is refused");
        ICHECK(!client_id_build(buf, 22, nullptr, efuse_of(mA)), "a null prefix is refused");
    }

    /* 6. a refusal leaves the output buffer exactly as it was, every byte: the
     * firmware passes moduleId (holding its default) and prints "keeping the
     * default".  A 24-byte buffer, the tail filled with 'Z', holds each default. */
    {
        const char* defaults[2] = {"cio-ctrl-c3", "cio-reactive-c3"};
        for (int d = 0; d < 2; ++d) {
            char buf[24], ref[24];
            memset(buf, 'Z', sizeof buf);
            memcpy(buf, defaults[d], strlen(defaults[d]) + 1);
            memcpy(ref, buf, sizeof buf);
            /* prefix too long: 20 bytes + 12 = 32 > 31 */
            ICHECK(!client_id_build(buf, sizeof buf, "123456789-123456789-", efuse_of(mA)), "too-long prefix is refused");
            ICHECK(memcmp(buf, ref, sizeof buf) == 0, "too-long prefix: all 24 bytes unchanged");
            /* buffer too small: cap 21 for a 21-byte id, and cap 1, and cap 0 */
            ICHECK(!client_id_build(buf, 21, "cio-ctrl-", efuse_of(mA)), "cap 21 is refused");
            ICHECK(memcmp(buf, ref, sizeof buf) == 0, "cap 21: all 24 bytes unchanged");
            ICHECK(!client_id_build(buf, 1, "cio-ctrl-", efuse_of(mA)), "cap 1 is refused");
            ICHECK(memcmp(buf, ref, sizeof buf) == 0, "cap 1: all 24 bytes unchanged");
            ICHECK(!client_id_build(buf, 0, "cio-ctrl-", efuse_of(mA)), "cap 0 is refused");
            ICHECK(memcmp(buf, ref, sizeof buf) == 0, "cap 0: all 24 bytes unchanged");
            /* null prefix */
            ICHECK(!client_id_build(buf, sizeof buf, nullptr, efuse_of(mA)), "null prefix is refused");
            ICHECK(memcmp(buf, ref, sizeof buf) == 0, "null prefix: all 24 bytes unchanged");
            /* the default is still the string the board would keep */
            ICHECK(strcmp(buf, defaults[d]) == 0, "the default id is still there");
        }
    }

    /* 7. on success the id ends at its end of string and NOTHING after it is
     * touched: a 40-byte buffer filled with 'Z', every byte after the end is
     * still 'Z'.  Without this a write one byte past the end goes unseen unless
     * a sanitizer is on. */
    {
        const char* prefixes[3] = {"cio-ctrl-", "cio-react-", "cio-fp-s3-"};
        for (int k = 0; k < 3; ++k) {
            char buf[40];
            memset(buf, 'Z', sizeof buf);
            ICHECK(client_id_build(buf, sizeof buf, prefixes[k], efuse_of(mA)), "ids build into 40 bytes");
            const size_t total = strlen(prefixes[k]) + 12;
            ICHECK(buf[total] == '\0', "the id ends exactly after its 12 digits");
            bool tail_ok = true;
            for (size_t i = total + 1; i < sizeof buf; ++i) if (buf[i] != 'Z') tail_ok = false;
            ICHECK(tail_ok, "no byte after the end of the id is written");
        }
        /* a buffer of exactly the id and its end, with 'Z' after it */
        char two[32];
        memset(two, 'Z', sizeof two);
        ICHECK(client_id_build(two, 22, "cio-ctrl-", efuse_of(mA)), "exact fit builds");
        bool after_ok = true;
        for (size_t i = 22; i < sizeof two; ++i) if (two[i] != 'Z') after_ok = false;
        ICHECK(two[21] == '\0' && after_ok, "exact fit: the end is at byte 21 and nothing after it is written");
    }

    /* 8. the size rule of the state message (state_json.h) */
    {
        /* the reviewer's example: ns "_device/dual-throttle/status" (28),
         * val "bus=maker cached (global; per-device pinned) (UNKNOWN KEY IGNORED)" (66),
         * id "cio-ctrl-00005e0053a1" (21), ts "95.123" (6), seq "9" (1): 194 bytes
         * as ArduinoJson writes it.  The old 192-byte buffer cut it. */
        const size_t example = state_json_len(28, 66, 21, 6, 1);
        ICHECK(example == 194, "the reviewer's example is 194 bytes");
        ICHECK(!state_json_fits(example, 192), "194 bytes do not fit 192: never sent cut");
        ICHECK(state_json_fits(example, STATE_PAYLOAD_CAP), "194 bytes fit the payload buffer of the firmware");
        /* the longest answer with the longest id fits, with its end */
        ICHECK(CLIENT_ID_MAX_LEN == 31, "the longest id is 31 bytes");
        ICHECK(STATE_JSON_FIXED == 72, "the message without its variable parts is 72 bytes");
        ICHECK(STATE_JSON_WORST == 72 + 38 + 95 + 31 + 11 + 10, "the longest answer is the sum of its parts");
        ICHECK(state_json_fits(STATE_JSON_WORST, STATE_PAYLOAD_CAP), "the longest answer fits the payload buffer");
        ICHECK(!state_json_fits(STATE_JSON_WORST, STATE_JSON_WORST), "no room for the end of string: does not fit");
        ICHECK(state_json_fits(STATE_JSON_WORST, STATE_JSON_WORST + 1), "one byte for the end: fits");
        ICHECK(!state_json_fits(0, 0), "a buffer of 0 bytes holds nothing");
        /* the old id (4 hex, 13 bytes) needs 8 bytes less than the new one (21) */
        ICHECK(state_json_len(28, 66, 21, 6, 1) - state_json_len(28, 66, 13, 6, 1) == 8, "the new id costs 8 bytes");
        /* the answers of the other two programs with their longest id (22) */
        ICHECK(state_json_fits(state_json_len(38, 95, 22, 11, 10), STATE_PAYLOAD_CAP), "longest answer with a 22-byte id fits");
    }

    ci_fail += state_json_tests(&ci_checks);
    if (out_checks) *out_checks += ci_checks;
    if (ci_fail == 0)
        printf("   [client_id] %d checks, 0 failed\n", ci_checks);
    else
        printf("   [client_id] %d checks, %d FAILED\n", ci_checks, ci_fail);
    return ci_fail;
}
