/*
 * announce_word_selftest.cpp -- the build and health words of a device's announcement, in the form each substrate
 * carries (env native_announce_word).
 *
 * A classic CAN frame carries 7 text bytes, so the 8 hexadecimal digits of a 32-bit word cannot go as text there; they
 * go as a tagged int32 instead (announce_pack.h).  The checks run the firmware's own code (announce_pack.h and
 * bus_frame.cpp) against bytes that Python's codec and device_announce produced (announce_word_corpus_generated.h):
 *
 *   - the form chosen for each substrate's text room (MQTT unlimited, UART 200, CAN 7);
 *   - the five bytes of each word, tag and little-endian int32, equal to Python's;
 *   - a word with its top bit set is a negative int32, and decodes back to the same 32 bits;
 *   - the frame is 5 bytes and fits 8, where the 9-byte text is refused;
 *   - the text form is the 8 digits Python reads.
 *
 *   pio run -e native_announce_word && .pio/build/native_announce_word/program      Exit 0 = every check passed.
 */
#include "announce_pack.h"
#include "bus_frame.h"

#include "announce_word_corpus_generated.h"

#include <cstdio>
#include <cstring>
#include <cstdint>

static int g_fail = 0, g_checks = 0;
#define CHECK(c) do { ++g_checks; if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++g_fail; } } while (0)

int main() {
    /* the form follows the room of a text */
    CHECK(ann_word_form((size_t)-1) == AnnWordForm::HexText);            /* MQTT: no frame */
    CHECK(ann_word_form(bus_value_text_room(1 + kBusFrameMaxString)) == AnnWordForm::HexText);   /* UART: 200 */
    CHECK(ann_word_form(8) == AnnWordForm::HexText && ann_word_form(7) == AnnWordForm::Int32);   /* the edge is 8 digits */
    CHECK(ann_word_form(bus_value_text_room(8)) == AnnWordForm::Int32);   /* CAN: a frame of 8 bytes holds a text of 7 */
    CHECK(ann_word_form(0) == AnnWordForm::Int32);
    CHECK(bus_value_text_room(8) == 7 && kAnnWordHexDigits == 8);

    for (int i = 0; i < kAnnounceWordCaseCount; i++) {
        const AnnounceWordCase& c = kAnnounceWordCases[i];
        const int32_t s = ann_word_as_int32(c.word);
        CHECK(s == c.as_signed);
        CHECK(((c.word & 0x80000000u) != 0) == (s < 0));                  /* the top bit is the sign */
        CHECK((uint32_t)s == c.word);                                     /* and the 32 bits come back */

        uint8_t v[kBusValueMaxNumeric];
        const size_t n = bus_value_encode_i32(s, v);
        CHECK(n == 5 && n <= 8);
        CHECK(n == 5 && memcmp(v, c.can_bytes, 5) == 0);
        if (n != 5 || memcmp(v, c.can_bytes, 5) != 0) printf("  word %08x: C++ bytes differ from Python's\n", c.word);

        /* what a receiver of the frame reads: a number, exactly the signed value */
        double num = 0;
        char text[16];
        CHECK(bus_value_decode(v, n, &num, text, sizeof text) == BusValueKind::Number);
        CHECK(num == (double)c.as_signed && (uint32_t)(int32_t)num == c.word);

        /* the text form: the digits Python reads */
        char hex[9];
        ann_hex32(c.word, hex);
        CHECK(strcmp(hex, c.hex) == 0 && strlen(hex) == kAnnWordHexDigits);
        uint8_t t[16];
        CHECK(bus_value_encode_str(hex, t, 8) == 0);                       /* 9 bytes: refused on a CAN frame, as ever */
        CHECK(bus_value_encode_str(hex, t, 1 + kBusFrameMaxString) == 9);  /* and whole on a UART frame */
    }
    printf("native_announce_word: %d checks, %d failed\n", g_checks, g_fail);
    return g_fail ? 1 : 0;
}
