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

#include <cstdio>
#include <cstring>
#include <string>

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

    if (out_checks) *out_checks += ci_checks;
    if (ci_fail == 0)
        printf("   [client_id] %d checks, 0 failed\n", ci_checks);
    else
        printf("   [client_id] %d checks, %d FAILED\n", ci_checks, ci_fail);
    return ci_fail;
}
