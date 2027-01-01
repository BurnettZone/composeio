/*
 * bus_json_text.h -- text in and out of a JSON string, as JSON says it (RFC 8259), for the MQTT transport.
 *
 * OUT.  A text value, a namespace and a source name are put between quotes in the message a board publishes.  A quote,
 * a backslash or a control character inside them ends the string early or breaks the message, so BusJsonText writes the
 * escapes JSON asks for and no others:
 *
 *     "  ->  \"        \  ->  \\        backspace, form feed, line feed, carriage return, tab  ->  \b \f \n \r \t
 *     any other byte under 0x20  ->  \u00xx (lower case, four digits)
 *
 * Everything else, a slash, the byte 0x7f, and every UTF-8 character, goes out as it is.  That is the output of
 * Python's json.dumps(text, ensure_ascii=False), byte for byte, and a test pins it.  The room of the message is counted
 * AFTER escaping: a text of 100 quotes needs 200 bytes.
 *
 * A text that is not well-formed UTF-8 is not sent.  JSON text is UTF-8, and a reader (Python's json, a broker's topic
 * rules) is entitled to refuse the message whole; the rule of the bus is that what is sent is valid or not sent, so the
 * builder says "invalid" (kBusJsonInvalidText) and the sender counts it as a refusal, like a text that is too long.  The
 * same holds for a number that is not finite (JSON has no nan or inf).
 *
 * IN.  bus_json_read reads a string literal and understands every escape JSON has: \" \\ \/ \b \f \n \r \t and \uXXXX,
 * with a surrogate pair giving one character of four bytes.  A text it cannot take is refused, never read wrongly:
 * an escape that does not exist, a \u that is not four hex digits, a lone surrogate, \u0000 (a C string cannot hold it),
 * and a result that is not well-formed UTF-8.  (Before, \u0041 was read as the five characters "u0041" and every
 * other escape lost its backslash.)  The room is counted in bytes of the result.
 * A literal that was begun and is refused leaves its buffer empty; where there is no literal at all, the buffer is not touched.
 * bus_json_read_counted is the same reader for a caller that compares texts by length and bytes: it takes \u0000 as the
 * byte 0 and gives the length of the result.  Everything else it answers as bus_json_read does, and the two share one body
 * (bus_json_read_body, a template with one flag), so there is no second string reader.  The answers of bus_json_read and bus_json_read_into do not change.
 *
 * Pure C++ (no ESP-IDF), run by native_mqtt_json and native_mailbox.
 */
#ifndef BUS_JSON_TEXT_H
#define BUS_JSON_TEXT_H

#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstring>

/* What a builder returns instead of a length when the message cannot be valid JSON, or a valid topic. */
static constexpr int kBusJsonInvalidText = -2;   /* a text or a name that is not well-formed UTF-8 */
static constexpr int kBusJsonNotFinite = -3;     /* a number that is nan or inf */
static constexpr int kBusTopicWildcard = -4;     /* a name with an MQTT wildcard (+ or #): not a topic one can publish to */

/* Well-formed UTF-8 (RFC 3629): no overlong form, no surrogate, nothing above U+10FFFF, no stray continuation byte. */
inline bool bus_utf8_valid(const char* s, size_t n) {
    size_t i = 0;
    while (i < n) {
        const unsigned char c = (unsigned char)s[i];
        size_t len;
        uint32_t cp;
        if (c < 0x80) { i++; continue; }
        else if (c >= 0xC2 && c <= 0xDF) { len = 2; cp = c & 0x1F; }
        else if (c >= 0xE0 && c <= 0xEF) { len = 3; cp = c & 0x0F; }
        else if (c >= 0xF0 && c <= 0xF4) { len = 4; cp = c & 0x07; }
        else return false;
        if (i + len > n) return false;
        for (size_t k = 1; k < len; k++) {
            const unsigned char d = (unsigned char)s[i + k];
            if ((d & 0xC0) != 0x80) return false;
            cp = (cp << 6) | (d & 0x3F);
        }
        if (len == 3 && (cp < 0x800 || (cp >= 0xD800 && cp <= 0xDFFF))) return false;
        if (len == 4 && (cp < 0x10000 || cp > 0x10FFFF)) return false;
        i += len;
    }
    return true;
}

/* A message being written into `out` of `cap` bytes.  It counts what the whole message needs (`need`, terminator not
 * included) whether or not it fits, as snprintf does, and writes only what fits, so the caller asks bus_fits(finish()). */
struct BusJsonText {
    char* out;
    size_t cap;
    size_t need = 0;
    bool invalid = false;       /* a text was not well-formed UTF-8 */
    bool not_finite = false;    /* a number was nan or inf */

    BusJsonText(char* o, size_t c) : out(o), cap(c) {}

    void put(char c) {
        if (out && need + 1 < cap) out[need] = c;
        need++;
    }
    void lit(const char* s) { for (; *s; s++) put(*s); }
    /* JSON text that is already whole (one value, checked by bus_json_valid in bus_mqtt_build.h): written as it is */
    void raw(const char* s) { lit(s); }
    /* a JSON string body: the text of `s`, escaped */
    void esc(const char* s) {
        const size_t n = strlen(s);
        if (!bus_utf8_valid(s, n)) { invalid = true; return; }
        static const char* hex = "0123456789abcdef";
        for (size_t i = 0; i < n; i++) {
            const unsigned char c = (unsigned char)s[i];
            switch (c) {
                case '"': put('\\'); put('"'); break;
                case '\\': put('\\'); put('\\'); break;
                case '\b': put('\\'); put('b'); break;
                case '\f': put('\\'); put('f'); break;
                case '\n': put('\\'); put('n'); break;
                case '\r': put('\\'); put('r'); break;
                case '\t': put('\\'); put('t'); break;
                default:
                    if (c < 0x20) {
                        lit("\\u00");
                        put(hex[c >> 4]);
                        put(hex[c & 0xF]);
                    } else {
                        put((char)c);
                    }
            }
        }
    }
    void number(double v) {
        if (!std::isfinite(v)) { not_finite = true; return; }
        char t[40];
        snprintf(t, sizeof(t), "%.10g", v);
        lit(t);
    }
    void unsigned_number(unsigned long v) {
        char t[24];
        snprintf(t, sizeof(t), "%lu", v);
        lit(t);
    }
    /* terminate; the length the whole message needs, or kBusJsonInvalidText / kBusJsonNotFinite */
    int finish() {
        if (out && cap) out[need < cap ? need : cap - 1] = '\0';
        if (invalid) return kBusJsonInvalidText;
        if (not_finite) return kBusJsonNotFinite;
        return (int)need;
    }
};

enum class BusJsonRead : uint8_t {
    Ok,
    NotString,     /* the value is not a string literal */
    Unterminated,  /* the literal does not end */
    TooLong,       /* well formed so far, and more text than `cap - 1` bytes: refused whole */
    BadEscape,     /* an escape JSON does not have, a bad \u, a lone surrogate, or \u0000 */
    BadText,       /* the result is not well-formed UTF-8 */
};

inline int bus_hex_digit(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

/* four hex digits at p, or -1 */
inline int32_t bus_hex4(const char* p) {
    int32_t v = 0;
    for (int i = 0; i < 4; i++) {
        const int d = p[i] ? bus_hex_digit(p[i]) : -1;
        if (d < 0) return -1;
        v = (v << 4) | d;
    }
    return v;
}

/* The reading itself, for both readers below.  kNul: \u0000 is the byte 0 and the length of the result is given in *len_out (the
 * result is then a length, not a C string).  The two readers are two instances of one template: the one without kNul has exactly
 * the code it had before, so the boards that use bus_json_read are not made larger by the other.
 * It may leave part of a refused text in buf, unterminated: the callers clear it. */
template <bool kNul>
inline BusJsonRead bus_json_read_body(const char* p, char* buf, size_t cap, size_t* len_out) {
    if (kNul && len_out) *len_out = 0;
    if (!p || *p != '"' || !buf || cap == 0) return BusJsonRead::NotString;
    p++;
    size_t n = 0;
    while (*p && *p != '"') {
        char piece[4];
        size_t len = 1;
        if (*p == '\\') {
            const char e = p[1];
            if (!e) break;                                 /* a backslash at the very end: the literal does not end */
            size_t adv = 2;
            switch (e) {
                case '"': piece[0] = '"'; break;
                case '\\': piece[0] = '\\'; break;
                case '/': piece[0] = '/'; break;
                case 'b': piece[0] = '\b'; break;
                case 'f': piece[0] = '\f'; break;
                case 'n': piece[0] = '\n'; break;
                case 'r': piece[0] = '\r'; break;
                case 't': piece[0] = '\t'; break;
                case 'u': {
                    int32_t cp = bus_hex4(p + 2);
                    if (cp < 0) return BusJsonRead::BadEscape;
                    adv = 6;
                    if (cp >= 0xD800 && cp <= 0xDBFF) {
                        if (p[6] != '\\' || p[7] != 'u') return BusJsonRead::BadEscape;
                        const int32_t lo = bus_hex4(p + 8);
                        if (lo < 0xDC00 || lo > 0xDFFF) return BusJsonRead::BadEscape;
                        cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00);
                        adv = 12;
                    } else if (cp >= 0xDC00 && cp <= 0xDFFF) {
                        return BusJsonRead::BadEscape;
                    } else if (cp == 0 && !kNul) {
                        return BusJsonRead::BadEscape;
                    }
                    if (cp < 0x80) { piece[0] = (char)cp; len = 1; }
                    else if (cp < 0x800) { piece[0] = (char)(0xC0 | (cp >> 6)); piece[1] = (char)(0x80 | (cp & 0x3F)); len = 2; }
                    else if (cp < 0x10000) {
                        piece[0] = (char)(0xE0 | (cp >> 12)); piece[1] = (char)(0x80 | ((cp >> 6) & 0x3F));
                        piece[2] = (char)(0x80 | (cp & 0x3F)); len = 3;
                    } else {
                        piece[0] = (char)(0xF0 | (cp >> 18)); piece[1] = (char)(0x80 | ((cp >> 12) & 0x3F));
                        piece[2] = (char)(0x80 | ((cp >> 6) & 0x3F)); piece[3] = (char)(0x80 | (cp & 0x3F)); len = 4;
                    }
                    break;
                }
                default: return BusJsonRead::BadEscape;
            }
            if (n + len + 1 > cap) return BusJsonRead::TooLong;
            memcpy(buf + n, piece, len);
            n += len;
            p += adv;
            continue;
        }
        if (n + 2 > cap) return BusJsonRead::TooLong;     /* one more byte and the terminator do not fit */
        buf[n++] = *p++;
    }
    if (*p != '"') return BusJsonRead::Unterminated;
    buf[n] = '\0';
    if (!bus_utf8_valid(buf, n)) return BusJsonRead::BadText;
    if (kNul && len_out) *len_out = n;
    return BusJsonRead::Ok;
}

/* The reading as before: \u0000 is refused, the buffer may be left part written (bus_json_read clears it). */
inline BusJsonRead bus_json_read_into(const char* p, char* buf, size_t cap) {
    return bus_json_read_body<false>(p, buf, cap, nullptr);
}

/* Read the string literal at p into buf (cap bytes, terminator included).
 *   Ok:         buf holds the text, terminated.
 *   a string literal that was begun and is refused (Unterminated, TooLong, BadEscape, BadText): buf is EMPTY
 *               (buf[0] = 0).  No part of a refused text is left in it, so a caller that does not look at the answer
 *               still never sees the head of a text that was refused.
 *   NotString:  there is no string literal at p (a missing field, a number, null, a bracket): buf is NOT touched, so a
 *               default the caller put there stays. */
inline BusJsonRead bus_json_read(const char* p, char* buf, size_t cap) {
    const BusJsonRead r = bus_json_read_into(p, buf, cap);
    if (r != BusJsonRead::Ok && r != BusJsonRead::NotString) buf[0] = '\0';
    return r;
}

/* As bus_json_read, but \u0000 is read as the byte 0 and the length of the result is given: *len is the number of bytes in buf
 * (a result may hold zero bytes, so strlen is not its length), 0 when the answer is not Ok.  Compare two results by length
 * and bytes (memcmp), never with strcmp.  The same refusals as bus_json_read otherwise, and the same buffer rules. */
inline BusJsonRead bus_json_read_counted(const char* p, char* buf, size_t cap, size_t* len) {
    const BusJsonRead r = bus_json_read_body<true>(p, buf, cap, len);
    if (r != BusJsonRead::Ok && r != BusJsonRead::NotString) buf[0] = '\0';
    return r;
}

#endif /* BUS_JSON_TEXT_H */
