/*
 * mv_core.cpp -- see mv_core.h.  Pure C++, no allocation.
 */
#include "mv_core.h"

#include "bus_json_text.h"
#include "net_url.h"

#include <cstdio>
#include <cstdlib>
#include <cstring>

/* ------------------------------------------------------------------ */
/* Reading the JSON text                                               */
/* ------------------------------------------------------------------ */
/* An empty descriptor to copy from: assigning `MvDescriptor()` would build a second one on the stack first. */
static const MvDescriptor kEmpty;

namespace {

void ws(const char*& p) { while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n') ++p; }

bool starts(const char* p, const char* word) { return !strncmp(p, word, strlen(word)); }

/* The value of the four hex digits at p, or -1. */
int hex4(const char* p) {
    int v = 0;
    for (int i = 0; i < 4; ++i) {
        const int d = bus_hex_digit(p[i]);
        if (d < 0) return -1;
        v = v * 16 + d;
    }
    return v;
}

/* The end of the string literal that begins at p (a quote): the character after its closing quote.  Checks the
 * grammar only (no raw control character, every escape one JSON has, no surrogate escape on its own: Python cannot
 * write such a string out, so it refuses the description); the text is read by bus_json_read.  nullptr if it does not
 * end or is not well formed. */
const char* lit_end(const char* p) {
    if (*p != '"') return nullptr;
    ++p;
    for (;;) {
        const unsigned char c = (unsigned char)*p;
        if (c < 0x20) return nullptr;                    /* also the end of the text */
        ++p;
        if (c == '"') return p;
        if (c != '\\') continue;
        const char e = *p;
        if (e == 'u') {
            ++p;
            int unit = hex4(p);
            if (unit < 0) return nullptr;
            p += 4;
            if (unit >= 0xDC00 && unit <= 0xDFFF) return nullptr;      /* a low surrogate on its own */
            if (unit >= 0xD800 && unit <= 0xDBFF) {                   /* a high one must be followed by a low one */
                if (p[0] != '\\' || p[1] != 'u') return nullptr;
                unit = hex4(p + 2);
                if (unit < 0xDC00 || unit > 0xDFFF) return nullptr;
                p += 6;
            }
        } else if (e && strchr("\"\\/bfnrt", e)) {
            ++p;
        } else {
            return nullptr;
        }
    }
}

/* The end of the number (or of NaN, Infinity, -Infinity) at p.  *integer: no fraction and no exponent. */
const char* num_end(const char* p, bool* integer) {
    *integer = false;
    if (starts(p, "NaN")) return p + 3;
    if (starts(p, "Infinity")) return p + 8;
    if (starts(p, "-Infinity")) return p + 9;
    const char* q = p;
    if (*q == '-') ++q;
    if (*q == '0') ++q;
    else if (*q >= '1' && *q <= '9') { while (*q >= '0' && *q <= '9') ++q; }
    else return nullptr;
    *integer = true;
    if (*q == '.') {
        ++q;
        if (!(*q >= '0' && *q <= '9')) return nullptr;
        while (*q >= '0' && *q <= '9') ++q;
        *integer = false;
    }
    if (*q == 'e' || *q == 'E') {
        ++q;
        if (*q == '+' || *q == '-') ++q;
        if (!(*q >= '0' && *q <= '9')) return nullptr;
        while (*q >= '0' && *q <= '9') ++q;
        *integer = false;
    }
    return q;
}

/* two string literals that spell the same text, by length and bytes: an escaped NUL (\u0000) is a byte like any other.
 * LIMIT: a key that decodes to more than 95 bytes does not fit the two buffers of 96 bytes here and is compared by its
 * spelling, so a repeat of such a key spelled two ways is not seen (Python sees it): see mv_core.h kMvDescMax. */
bool same_key(const char* a, const char* b) {
    const char* ae = lit_end(a);
    const char* be = lit_end(b);
    if (!ae || !be) return false;
    const bool plain = !memchr(a, '\\', (size_t)(ae - a)) && !memchr(b, '\\', (size_t)(be - b));
    if (plain) return ae - a == be - b && !memcmp(a, b, (size_t)(ae - a));
    char x[96], y[96];
    size_t xn = 0, yn = 0;
    if (bus_json_read_counted(a, x, sizeof x, &xn) == BusJsonRead::Ok && bus_json_read_counted(b, y, sizeof y, &yn) == BusJsonRead::Ok)
        return xn == yn && !memcmp(x, y, xn);
    return ae - a == be - b && !memcmp(a, b, (size_t)(ae - a));    /* a key too long to compare decoded: by its spelling */
}

/* A value that is known to be well formed (it was read before): the end of it, found by its brackets. */
const char* step_over(const char* p) {
    ws(p);
    if (*p == '"') return lit_end(p);
    if (*p != '{' && *p != '[') {
        while (*p && !strchr(",]} \t\r\n", *p)) ++p;
        return p;
    }
    int depth = 0;
    do {
        const char c = *p;
        if (c == '"') { p = lit_end(p); continue; }
        if (c == '{' || c == '[') ++depth;
        else if (c == '}' || c == ']') --depth;
        ++p;
    } while (depth > 0 && *p);
    return p;
}

/* Is the key at `key` one that an earlier member of the object that begins at `obj` already has?  The earlier members
 * were read before and are well formed. */
bool key_seen(const char* obj, const char* key) {
    const char* p = obj + 1;
    for (;;) {
        ws(p);
        if (p == key) return false;
        const char* k = p;
        p = lit_end(p);
        if (!p) return false;
        ws(p);
        ++p;                                                   /* the colon */
        if (same_key(k, key)) return true;
        p = step_over(p);
        ws(p);
        ++p;                                                   /* the comma */
    }
}

/* The start of the innermost object that is open at `key`, which stands inside `depth` open objects and arrays of the text
 * that begins at `text` (well formed up to `key`).  One pass, no stack: the last opener that brought the depth to `depth`. */
const char* object_start(const char* text, const char* key, int depth) {
    const char* start = nullptr;
    int d = 0;
    for (const char* p = text; p < key;) {
        const char c = *p;
        if (c == '"') {
            p = lit_end(p);
            if (!p) return nullptr;
            continue;
        }
        if (c == '{' || c == '[') {
            if (++d == depth) start = p;
        } else if (c == '}' || c == ']') {
            --d;
        }
        ++p;
    }
    return start;
}

/* The end of the JSON value at p, or nullptr if it is not well formed.  NO RECURSION and no limit of nesting that a text
 * could meet: what is open is a count and one bit for each level, and a text of at most kMvDescMax bytes cannot be well
 * formed and nest deeper than kMvJsonDepth levels (a level takes two bytes, its opener and its closer).  `text` is where the
 * whole text begins.  schema_at (not null): the place of the value of "schema" in the top object. */
const char* skip_json(const char* text, const char* p, const char** schema_at) {
    uint8_t is_object[kMvJsonDepth / 8];                       /* bit n of the levels that are open: an object, not an array */
    int n = 0;
    enum { kValue, kMember, kAfter } st = kValue;              /* a value, the key of a member, or a value has just ended */
    for (;;) {
        if (st == kMember) {
            ws(p);
            const char* const key = p;
            p = lit_end(p);
            if (!p) return nullptr;
            ws(p);
            if (*p != ':') return nullptr;
            ++p;
            ws(p);
            const char* const obj = object_start(text, key, n);
            if (!obj || key_seen(obj, key)) return nullptr;
            if (schema_at && n == 1) {
                char k[8];
                if (bus_json_read(key, k, sizeof k) == BusJsonRead::Ok && !strcmp(k, "schema")) *schema_at = p;
            }
            st = kValue;
        } else if (st == kValue) {
            ws(p);
            const char c = *p;
            if (c == '{' || c == '[') {
                if (n >= kMvJsonDepth) return nullptr;         /* more openers than a well formed text of this size can hold */
                if (c == '{') is_object[n >> 3] = (uint8_t)(is_object[n >> 3] | (1u << (n & 7)));
                else is_object[n >> 3] = (uint8_t)(is_object[n >> 3] & ~(1u << (n & 7)));
                ++n;
                ++p;
                ws(p);
                if (*p == (c == '{' ? '}' : ']')) { ++p; --n; st = kAfter; }
                else st = c == '{' ? kMember : kValue;
                continue;
            }
            switch (c) {
            case '"': p = lit_end(p); break;
            case 't': p = starts(p, "true") ? p + 4 : nullptr; break;
            case 'f': p = starts(p, "false") ? p + 5 : nullptr; break;
            case 'n': p = starts(p, "null") ? p + 4 : nullptr; break;
            default: { bool integer; p = num_end(p, &integer); break; }
            }
            if (!p) return nullptr;
            st = kAfter;
        } else {
            if (n == 0) return p;
            ws(p);
            const bool object = (is_object[(n - 1) >> 3] >> ((n - 1) & 7)) & 1u;
            if (*p == ',') { ++p; st = object ? kMember : kValue; }
            else if (*p == (object ? '}' : ']')) { ++p; --n; }
            else return nullptr;
        }
    }
}

}  // namespace

/* ------------------------------------------------------------------ */
/* The checks of a url (spec 108, IF-MEDIA-VARIANT), as media.py makes them */
/* ------------------------------------------------------------------ */
namespace {

constexpr size_t kUrlChars = 512;

/* a character that NFKC turns into one of / ? # @ : (urlsplit refuses such a host part) */
bool nfkc_delimiter(uint32_t cp) {
    static const uint32_t kList[] = {0x2047, 0x2048, 0x2049, 0x2100, 0x2101, 0x2105, 0x2106, 0x2a74, 0xfe13, 0xfe16,
                                     0xfe55, 0xfe56, 0xfe5f, 0xfe6b, 0xff03, 0xff0f, 0xff1a, 0xff1f, 0xff20};
    for (uint32_t c : kList)
        if (c == cp) return true;
    return false;
}

/* the code point at s (well-formed UTF-8: the text was checked) and its length */
uint32_t code_point(const char* s, size_t* len) {
    const unsigned char c = (unsigned char)s[0];
    if (c < 0x80) { *len = 1; return c; }
    if (c < 0xE0) { *len = 2; return ((uint32_t)(c & 0x1F) << 6) | (s[1] & 0x3F); }
    if (c < 0xF0) { *len = 3; return ((uint32_t)(c & 0x0F) << 12) | ((uint32_t)(s[1] & 0x3F) << 6) | (s[2] & 0x3F); }
    *len = 4;
    return ((uint32_t)(c & 0x07) << 18) | ((uint32_t)(s[1] & 0x3F) << 12) | ((uint32_t)(s[2] & 0x3F) << 6) | (s[3] & 0x3F);
}

/* a control character as Unicode names it (category Cc): C0, DEL and C1 */
bool has_control(const char* s) {
    for (; *s; ++s) {
        const unsigned char c = (unsigned char)*s;
        if (c < 0x20 || c == 0x7F) return true;
        if (c == 0xC2 && (unsigned char)s[1] >= 0x80 && (unsigned char)s[1] <= 0x9F) return true;
    }
    return false;
}

bool all_hex(const char* s, size_t n) {
    for (size_t i = 0; i < n; ++i)
        if (bus_hex_digit(s[i]) < 0) return false;
    return n > 0;
}

/* an IPv4 address as ipaddress reads it: four parts, no leading zero, none above 255 */
bool ipv4_text(const char* s, size_t n) {
    int parts = 0;
    size_t i = 0;
    while (i <= n) {
        size_t j = i;
        int v = 0;
        while (j < n && s[j] >= '0' && s[j] <= '9' && j - i < 4) { v = v * 10 + (s[j] - '0'); ++j; }
        const size_t digits = j - i;
        if (!digits || digits > 3 || (digits > 1 && s[i] == '0') || v > 255) return false;
        ++parts;
        if (j == n) break;
        if (s[j] != '.') return false;
        i = j + 1;
        if (i == n) return false;
    }
    return parts == 4;
}

/* the text between the brackets of a host: IPvFuture, or an IPv6 address with an optional scope (Python's ipaddress) */
bool bracket_host_ok(const char* h, size_t n) {
    if (n && h[0] == 'v') {                                    /* v<hex>.<anything> */
        size_t i = 1;
        while (i < n && bus_hex_digit(h[i]) >= 0) ++i;
        return i > 1 && i + 1 < n && h[i] == '.';
    }
    const char* pct = (const char*)memchr(h, '%', n);
    if (pct) {
        const size_t scope = n - (size_t)(pct - h) - 1;
        if (!scope || memchr(pct + 1, '%', scope) || memchr(pct + 1, '/', scope)) return false;
        n = (size_t)(pct - h);
    }
    const char* g[12];                                         /* the groups between colons */
    size_t gl[12];
    int ng = 0;
    size_t start = 0;
    for (size_t i = 0; i <= n; ++i) {
        if (i < n && h[i] != ':') continue;
        if (ng == 11) return false;
        g[ng] = h + start; gl[ng] = i - start; ++ng;
        start = i + 1;
    }
    if (ng < 3) return false;
    if (memchr(g[ng - 1], '.', gl[ng - 1])) {                  /* an IPv4 tail is two groups */
        if (!ipv4_text(g[ng - 1], gl[ng - 1])) return false;
        g[ng - 1] = "1"; gl[ng - 1] = 1;
        g[ng] = "1"; gl[ng] = 1;
        ++ng;
    }
    if (ng > 9) return false;
    int skip = -1, hi = ng, lo = 0;
    for (int i = 1; i < ng - 1; ++i)
        if (!gl[i]) { if (skip >= 0) return false; skip = i; }
    if (skip >= 0) {
        hi = skip;
        lo = ng - skip - 1;
        if (!gl[0] && --hi) return false;
        if (!gl[ng - 1] && --lo) return false;
        if (8 - (hi + lo) < 1) return false;
    } else if (ng != 8 || !gl[0] || !gl[ng - 1]) {
        return false;
    }
    for (int i = 0; i < hi; ++i)
        if (gl[i] > 4 || !all_hex(g[i], gl[i])) return false;
    for (int i = ng - lo; i < ng; ++i)
        if (gl[i] > 4 || !all_hex(g[i], gl[i])) return false;
    return true;
}

/* A query key as Python reads it: percent-decoded, '+' a space, then lower case.  The one non-ASCII character whose
 * lower case is ASCII is U+212A KELVIN SIGN, a k. */
bool query_key_denied(const char* k, size_t n) {
    static const char* const kDeny[] = {"password", "passwd", "pwd", "secret", "token", "apikey", "api_key",
                                        "access_token", "auth", "key", "user", "username", "login"};
    char t[16];
    size_t m = 0;
    for (size_t i = 0; i < n; ++i) {
        unsigned char c = (unsigned char)k[i];
        if (c == '+') {
            c = ' ';
        } else if (c == '%' && i + 2 < n && bus_hex_digit(k[i + 1]) >= 0 && bus_hex_digit(k[i + 2]) >= 0) {
            c = (unsigned char)(bus_hex_digit(k[i + 1]) * 16 + bus_hex_digit(k[i + 2]));
            i += 2;
        }
        if (m >= sizeof t) return false;                       /* longer than every key of the list */
        t[m++] = (char)c;
    }
    char u[16];
    size_t w = 0;
    for (size_t i = 0; i < m; ++i) {
        unsigned char c = (unsigned char)t[i];
        if (c == 0xE2 && i + 2 < m && (unsigned char)t[i + 1] == 0x84 && (unsigned char)t[i + 2] == 0xAA) { c = 'k'; i += 2; }
        if (c >= 'A' && c <= 'Z') c = (unsigned char)(c - 'A' + 'a');
        u[w++] = (char)c;
    }
    for (const char* d : kDeny)
        if (w == strlen(d) && !memcmp(u, d, w)) return true;
    return false;
}

}  // namespace

namespace {

bool ascii_alpha(char c) { return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z'); }

/* The port text of a url: empty, or ASCII digits whose value is at most 65535 (leading zeros do not count). */
bool port_text_ok(const char* s, size_t n) {
    size_t i = 0;
    while (i < n && s[i] == '0') ++i;
    if (n - i > 5) return false;
    long v = 0;
    for (size_t k = 0; k < n; ++k) {
        if (s[k] < '0' || s[k] > '9') return false;
        if (k >= i) v = v * 10 + (s[k] - '0');
    }
    return v <= 65535;
}

/* the authority of a url, as urlsplit reads it: no login, brackets only round a valid host, a host, a port */
bool authority_ok(const char* net, size_t nl) {
    if (memchr(net, '@', nl)) return false;
    const char* lb = (const char*)memchr(net, '[', nl);
    const char* rb = (const char*)memchr(net, ']', nl);
    if ((lb == nullptr) != (rb == nullptr)) return false;
    for (size_t i = 0; i < nl;) {                                  /* NFKC would turn it into / ? # @ or : */
        size_t len;
        if (nfkc_delimiter(code_point(net + i, &len))) return false;
        i += len;
    }
    const char* host = net;
    size_t host_len;
    const char* port;
    size_t port_len;
    if (lb) {
        if (lb != net) return false;                               /* nothing before the bracket */
        const char* close = (const char*)memchr(lb + 1, ']', nl - 1);
        host = lb + 1;
        host_len = (size_t)(close - host);
        const char* after = close + 1;
        const size_t al = (size_t)(net + nl - after);
        if (al && after[0] != ':') return false;                   /* nothing between the bracket and the port */
        port = al ? after + 1 : after;
        port_len = al ? al - 1 : 0;
        if (!bracket_host_ok(host, host_len)) return false;
    } else {
        const char* colon = (const char*)memchr(net, ':', nl);
        host_len = colon ? (size_t)(colon - net) : nl;
        port = colon ? colon + 1 : net + nl;
        port_len = colon ? nl - host_len - 1 : 0;
    }
    return host_len > 0 && port_text_ok(port, port_len);
}

/* url checks of media.py: at most 512 characters, no fragment, a scheme of the kind, an authority with a host and no
 * login, a port that is a number, no query key that may hold a secret.  (Control characters were refused before.) */
bool url_ok(const char* u, bool rtsp) {
    size_t chars = 0;
    for (const char* p = u; *p; ++p)
        if (((unsigned char)*p & 0xC0) != 0x80) ++chars;
    if (chars > kUrlChars || strchr(u, '#')) return false;
    const char* s = u;
    while (*s == ' ') ++s;                                         /* urlsplit strips leading spaces */
    const char* colon = strchr(s, ':');
    if (!colon || colon == s || !ascii_alpha(*s)) return false;
    char scheme[8];
    const size_t sl = (size_t)(colon - s);
    for (size_t i = 0; i < sl; ++i) {
        const char c = s[i];
        if (!(ascii_alpha(c) || (c >= '0' && c <= '9') || c == '+' || c == '-' || c == '.')) return false;
        if (i < sizeof scheme - 1) scheme[i] = (c >= 'A' && c <= 'Z') ? (char)(c - 'A' + 'a') : c;
    }
    if (sl > 5) return false;
    scheme[sl] = '\0';
    if (rtsp ? (strcmp(scheme, "rtsp") && strcmp(scheme, "rtsps")) : (strcmp(scheme, "http") && strcmp(scheme, "https"))) return false;
    if (colon[1] != '/' || colon[2] != '/') return false;
    const char* net = colon + 3;
    const char* rest = net + strcspn(net, "/?");
    if (!authority_ok(net, (size_t)(rest - net))) return false;
    const char* q = strchr(rest, '?');
    while (q && *q) {
        ++q;
        const char* amp = strchr(q, '&');
        const char* end = amp ? amp : q + strlen(q);
        const char* eq = (const char*)memchr(q, '=', (size_t)(end - q));
        if (end > q && query_key_denied(q, (size_t)((eq ? eq : end) - q))) return false;
        q = amp;
    }
    return true;
}

/* broker: host or host:port, host of 1 to 253 characters from [A-Za-z0-9.-], port 1 to 65535, no '@' */
bool broker_ok(const char* b) {
    const char* colon = strchr(b, ':');
    const size_t hl = colon ? (size_t)(colon - b) : strlen(b);
    if (hl < 1 || hl > 253) return false;
    for (size_t i = 0; i < hl; ++i) {
        const char c = b[i];
        if (!(ascii_alpha(c) || (c >= '0' && c <= '9') || c == '.' || c == '-')) return false;
    }
    if (!colon) return true;
    const size_t pl = strlen(colon + 1);
    if (pl < 1 || pl > 5) return false;
    long v = 0;
    for (size_t i = 0; i < pl; ++i) {
        if (colon[1 + i] < '0' || colon[1 + i] > '9') return false;
        v = v * 10 + (colon[1 + i] - '0');
    }
    return v >= 1 && v <= 65535;
}

/* [a-z][a-z0-9_]{0,31} */
bool id_ok(const char* s) {
    const size_t n = strlen(s);
    if (n < 1 || n > 32 || s[0] < 'a' || s[0] > 'z') return false;
    for (size_t i = 1; i < n; ++i)
        if (!((s[i] >= 'a' && s[i] <= 'z') || (s[i] >= '0' && s[i] <= '9') || s[i] == '_')) return false;
    return true;
}

}  // namespace

/* ------------------------------------------------------------------ */
/* The description: the four keys, the variants, the choice            */
/* ------------------------------------------------------------------ */
namespace {

/* One member after another of the object at p, which has been read as well formed.  f(key) reads the value at p and
 * leaves p after it; `key` is nullptr for a key main's reader could not take (too long, or an escape it refuses), which
 * no key of the description is.  false from f ends the walk. */
template <class F>
bool members(const char*& p, F f) {
    if (*p != '{') return false;
    ++p;
    ws(p);
    if (*p == '}') { ++p; return true; }
    for (;;) {
        ws(p);
        char key[24];
        const BusJsonRead r = bus_json_read(p, key, sizeof key);
        p = lit_end(p);
        ws(p);
        ++p;                                                    /* the colon */
        ws(p);
        if (!f(r == BusJsonRead::Ok ? key : nullptr)) return false;
        ws(p);
        if (*p == ',') { ++p; continue; }
        ++p;                                                    /* the closing brace */
        return true;
    }
}

/* a string value: whole text, no control character */
bool read_string(const char*& p, char* buf, size_t cap) {
    if (bus_json_read(p, buf, cap) != BusJsonRead::Ok || has_control(buf)) return false;
    p = lit_end(p);
    return true;
}

bool read_bool(const char*& p, bool* v) {
    if (starts(p, "true")) { *v = true; p += 4; return true; }
    if (starts(p, "false")) { *v = false; p += 5; return true; }
    return false;
}

/* an integer (not 360.0, not 3.6e2) from lo to hi */
bool read_int(const char*& p, long lo, long hi, long* v) {
    bool integer;
    const char* e = num_end(p, &integer);
    if (!e || !integer || *p == '-') return false;              /* every integer of the description is at least 1 or 0 */
    if (e - p > 9) return false;
    long x = 0;
    for (const char* q = p; q < e; ++q) x = x * 10 + (*q - '0');
    if (x < lo || x > hi) return false;
    *v = x;
    p = e;
    return true;
}

/* a finite number */
bool read_number(const char*& p, double* v) {
    bool integer;
    const char* e = num_end(p, &integer);
    if (!e) return false;
    const double x = strtod(p, nullptr);
    if (!(x - x == 0.0)) return false;                          /* nan or inf */
    *v = x;
    p = e;
    return true;
}

enum Transport : uint8_t { kTNone, kTBus, kTHttp, kTRtsp };

struct Variant {
    char id[kMvIdMax] = {0};
    bool jpeg = false;
    long w = 0, h = 0, maxb = 0;
    double fps = 0.0;
    Transport kind = kTNone;
    char lane[kMvIdMax] = {0};
    /* http-mjpeg: what its url says, found where the url is read (before the other keys are known).  The url itself is
     * not kept: only the place of its text, which is read again into the output if this variant is the one chosen. */
    const char* url_at = nullptr;
    bool http_ok = false;                      /* a url that net_parse_http_url reads, short enough, at an address that is allowed */
    NetHttpUrl u;
};

/* Nothing here is large: the url being checked is in the caller's work area, and the variant that is winning so far is
 * written straight into the caller's output. */
struct Reader {
    Reader(const MvEnvelope& e, char* work_url, MvDescriptor& o) : env(e), url(work_url), out(o) {}
    const MvEnvelope& env;
    char* const url;                           /* kMvDescMax + 1 bytes: the url, or the broker, being checked */
    MvDescriptor& out;                         /* the variant chosen so far (out.supported) */
    char ids[kMvMaxVariants][kMvIdMax];
    int nvar = 0;
    double best_fps = 0.0;
    uint32_t best_area = 0;
    bool live = true;
};

bool read_transport(const char*& p, Reader& r, Variant& v) {
    char kind[16] = {0};
    const char* url_at = nullptr;
    bool have_kind = false, have_lane = false, have_url = false, have_broker = false;
    r.url[0] = '\0';                                            /* holds the url, or the broker: a transport with both is refused */
    const bool ok = members(p, [&](const char* key) {
        if (!key) return false;
        if (!strcmp(key, "kind") && !have_kind) { have_kind = true; return read_string(p, kind, sizeof kind); }
        if (!strcmp(key, "lane") && !have_lane) { have_lane = true; return read_string(p, v.lane, sizeof v.lane); }
        if (!strcmp(key, "url") && !have_url) { have_url = true; url_at = p; return read_string(p, r.url, kMvDescMax + 1); }
        if (!strcmp(key, "broker") && !have_broker) { have_broker = true; return read_string(p, r.url, kMvDescMax + 1); }
        return false;
    });
    if (!ok || !have_kind) return false;
    if (!strcmp(kind, "bus")) {
        v.kind = kTBus;
        return have_lane && !have_url && id_ok(v.lane) && (!have_broker || broker_ok(r.url));
    }
    if (!strcmp(kind, "http-mjpeg")) v.kind = kTHttp;
    else if (!strcmp(kind, "rtsp")) v.kind = kTRtsp;
    else return false;                                          /* any other kind: the variant is invalid */
    if (!(have_url && !have_lane && !have_broker && url_ok(r.url, v.kind == kTRtsp))) return false;
    if (v.kind == kTHttp && net_parse_http_url(r.url, &v.u) && strlen(r.url) < kMvUrlMax) {
        v.http_ok = true;
        if (v.u.numeric) {                                      /* an address outside the ranges: dropped before the choice */
            char host[16];
            v.http_ok = v.u.host_len < sizeof host;
            if (v.http_ok) {
                memcpy(host, r.url + kNetHttpHostOffset, v.u.host_len);
                host[v.u.host_len] = '\0';
                v.http_ok = net_address_allowed(host);
            }
        }
        v.url_at = url_at;
    }
    return true;
}

bool read_variant(const char*& p, Reader& r, Variant& v) {
    unsigned seen = 0;
    char codec[8] = {0};
    const bool ok = members(p, [&](const char* key) {
        if (!key) return false;
        static const char* const kKeys[] = {"id", "codec", "width", "height", "max_fps", "max_frame_bytes", "transport"};
        unsigned bit = 0;
        for (unsigned i = 0; i < 7; ++i)
            if (!strcmp(key, kKeys[i])) bit = 1u << i;
        if (!bit || (seen & bit)) return false;
        seen |= bit;
        long x;
        switch (bit) {
        case 1: return read_string(p, v.id, sizeof v.id) && id_ok(v.id);
        case 2: return read_string(p, codec, sizeof codec) && (!strcmp(codec, "jpeg") || !strcmp(codec, "h264"));
        case 4: if (!read_int(p, 1, 16384, &x)) return false; v.w = x; return true;
        case 8: if (!read_int(p, 1, 16384, &x)) return false; v.h = x; return true;
        case 16: return read_number(p, &v.fps) && v.fps > 0.0 && v.fps <= 240.0;
        case 32: if (!read_int(p, 1, (long)kMvFrameBytesCeiling, &x)) return false; v.maxb = x; return true;
        default: return read_transport(p, r, v);
        }
    });
    v.jpeg = !strcmp(codec, "jpeg");
    return ok && seen == 127;
}

/* dst gets src, cut to fit and terminated (the reader does not call snprintf: it needs more stack than the reader's own frames) */
void copy_text(char* dst, size_t cap, const char* src) {
    const size_t n = strnlen(src, cap - 1);
    memcpy(dst, src, n);
    dst[n] = '\0';
}

/* does the variant fit what this build can realize? */
bool fits(const Reader& r, const Variant& v) {
    const MvEnvelope& e = r.env;
    const uint32_t cap = e.max_frame_bytes ? e.max_frame_bytes : kMvFrameBytesCeiling;
    if (!v.jpeg || v.w > e.max_width || v.h > e.max_height || (uint32_t)v.maxb > cap) return false;
    if (v.kind == kTBus) return e.bus;
    return v.kind == kTHttp && e.http && v.http_ok;
}

/* one variant has been read: keep it if it is the best that fits so far (the earlier one wins a tie).  false: the url
 * could not be read again (it was read whole before, with a larger room, so this does not happen). */
bool consider(Reader& r, const Variant& v) {
    if (!fits(r, v)) return true;
    const uint32_t area = (uint32_t)v.w * (uint32_t)v.h;
    if (r.out.supported && !(area > r.best_area || (area == r.best_area && v.fps > r.best_fps))) return true;
    MvDescriptor& d = r.out;
    d = kEmpty;
    if (v.kind == kTBus) {
        d.kind = MvKind::Bus;
        copy_text(d.lane, sizeof d.lane, v.lane);
    } else {
        if (bus_json_read(v.url_at, d.url, sizeof d.url) != BusJsonRead::Ok) return false;
        d.kind = MvKind::Http;
        d.host_len = (uint16_t)v.u.host_len;
        d.port = v.u.port;
        d.path_off = (uint16_t)v.u.path_off;
        d.numeric = v.u.numeric;
    }
    copy_text(d.variant, sizeof d.variant, v.id);
    d.width = (uint16_t)v.w;
    d.height = (uint16_t)v.h;
    d.rate = (float)v.fps;
    d.max_frame_bytes = (uint32_t)v.maxb;
    d.supported = true;
    r.best_area = area;
    r.best_fps = v.fps;
    return true;
}

bool read_variants(const char*& p, Reader& r) {
    if (*p != '[') return false;
    ++p;
    ws(p);
    for (;;) {
        if (r.nvar >= kMvMaxVariants) return false;                /* 1 to 8 variants (a ninth, or none, is refused) */
        Variant v;
        if (!read_variant(p, r, v)) return false;
        for (int i = 0; i < r.nvar; ++i)
            if (!strcmp(r.ids[i], v.id)) return false;             /* ids are unique */
        memcpy(r.ids[r.nvar++], v.id, sizeof v.id);
        if (!consider(r, v)) return false;
        ws(p);
        if (*p == ',') { ++p; ws(p); continue; }
        ++p;                                                       /* the closing bracket */
        return true;
    }
}

/* the four keys, each once, of the object at p (read as well formed, its schema already found to be ours) */
bool read_description(const char* p, Reader& r) {
    unsigned seen = 0;
    return members(p, [&](const char* key) {
        if (!key) return false;
        unsigned bit = 0;
        if (!strcmp(key, "schema")) bit = 1;
        else if (!strcmp(key, "live")) bit = 2;
        else if (!strcmp(key, "variants")) bit = 4;
        else if (!strcmp(key, "updated_at")) bit = 8;
        if (!bit || (seen & bit)) return false;
        seen |= bit;
        double t;
        switch (bit) {
        case 1: p = lit_end(p); return true;                       /* checked before: it is ours */
        case 2: return read_bool(p, &r.live);
        case 4: return read_variants(p, r);
        default: return read_number(p, &t) && t >= 0.0;
        }
    }) && seen == 15 && r.nvar >= 1;
}

}  // namespace

namespace {

/* mv_desc_parse with the room for the url given: `url` holds kMvDescMax + 1 bytes. */
MvDescStatus parse_in(const char* text, size_t len, const MvEnvelope& env, MvDescriptor& out, char* url) {
    out = kEmpty;
    if (!text) return MvDescStatus::Gone;
    if (len > kMvDescMax) return MvDescStatus::Unsupported;
    if (memchr(text, '\0', len) || !bus_utf8_valid(text, len)) return MvDescStatus::Bad;
    const char* p = text;
    ws(p);
    if (!*p) return MvDescStatus::Gone;
    if (starts(p, "null")) {
        const char* a = p + 4;
        ws(a);
        return *a ? MvDescStatus::Bad : MvDescStatus::Gone;
    }
    if (*p == '{') {
        const char* a = p + 1;
        ws(a);
        if (*a == '}') {
            ++a;
            ws(a);
            return *a ? MvDescStatus::Bad : MvDescStatus::Gone;
        }
    }
    if (*p != '{') return MvDescStatus::Bad;
    const char* schema_at = nullptr;
    const char* end = skip_json(text, p, &schema_at);
    if (!end) return MvDescStatus::Bad;
    ws(end);
    if (*end || !schema_at) return MvDescStatus::Bad;               /* something after the value, or no `schema` */
    char schema[24];
    if (bus_json_read(schema_at, schema, sizeof schema) != BusJsonRead::Ok || strcmp(schema, "composeio.media/1") != 0)
        return MvDescStatus::Unsupported;                           /* SCHEMA FIRST: of a whole text, whatever its other keys hold */
    Reader r(env, url, out);
    if (!read_description(p, r)) { out = kEmpty; return MvDescStatus::Bad; }
    if (!out.supported) { out = kEmpty; return MvDescStatus::Unsupported; }
    out.live = r.live;
    return MvDescStatus::Ok;
}

}  // namespace

MvDescStatus mv_desc_parse(const char* text, size_t len, const MvEnvelope& env, MvDescriptor& out, MvParseWork& work) {
    return parse_in(text, len, env, out, work.url);
}

MvDescStatus mv_desc_parse(const char* text, size_t len, const MvEnvelope& env, MvDescriptor& out) {
    char url[kMvDescMax + 1];
    return parse_in(text, len, env, out, url);
}

MvDescStatus mv_desc_parse(const char* text, const MvEnvelope& env, MvDescriptor& out) {
    return mv_desc_parse(text, text ? strnlen(text, kMvDescMax + 1) : 0, env, out);
}

bool mv_desc_host(const MvDescriptor& d, char* out, size_t cap) {
    if (d.kind != MvKind::Http || d.host_len + 1 > cap) return false;
    memcpy(out, d.url + kNetHttpHostOffset, d.host_len);
    out[d.host_len] = '\0';
    return true;
}

bool mv_desc_same_feed(const MvDescriptor& a, const MvDescriptor& b) {
    return a.kind == b.kind && !strcmp(a.variant, b.variant) && a.width == b.width && a.height == b.height &&
           a.max_frame_bytes == b.max_frame_bytes && !strcmp(a.url, b.url) && !strcmp(a.lane, b.lane);
}

/* ------------------------------------------------------------------ */
/* The stored copy                                                     */
/* ------------------------------------------------------------------ */
namespace {

uint32_t crc32_update(uint32_t crc, const uint8_t* p, size_t n) {
    crc = ~crc;
    for (size_t i = 0; i < n; ++i) {
        crc ^= p[i];
        for (int k = 0; k < 8; ++k) crc = (crc >> 1) ^ (0xEDB88320u & (0u - (crc & 1u)));
    }
    return ~crc;
}

void put_text(uint8_t* tmp, size_t& n, const char* s) {
    const size_t l = strlen(s);
    memcpy(tmp + n, s, l);
    n += l;
    tmp[n++] = 0;
}

}  // namespace

size_t mv_desc_pack(const MvDescriptor* d, uint8_t* buf, size_t cap) {
    uint8_t tmp[kMvStoreMax];
    size_t n = 0;
    tmp[n++] = 'M'; tmp[n++] = 'V'; tmp[n++] = 'D'; tmp[n++] = '3';
    tmp[n++] = !d ? 0 : (d->supported ? 1 : 2);                      /* 0 none, 1 a stream, 2 present and UNSUPPORTED */
    if (d && d->supported) {
        tmp[n++] = d->kind == MvKind::Bus ? 2 : 1;
        tmp[n++] = d->live ? 1 : 0;
        put_text(tmp, n, d->variant);
        put_text(tmp, n, d->kind == MvKind::Bus ? d->lane : d->url);
        tmp[n++] = (uint8_t)(d->width & 0xFF); tmp[n++] = (uint8_t)(d->width >> 8);
        tmp[n++] = (uint8_t)(d->height & 0xFF); tmp[n++] = (uint8_t)(d->height >> 8);
        int r = (int)(d->rate * 100.0f + 0.5f);
        if (r < 1) r = 1;
        if (r > 24000) r = 24000;
        tmp[n++] = (uint8_t)(r & 0xFF); tmp[n++] = (uint8_t)(r >> 8);
        const uint32_t mb = d->max_frame_bytes ? d->max_frame_bytes : 1;
        tmp[n++] = (uint8_t)mb; tmp[n++] = (uint8_t)(mb >> 8); tmp[n++] = (uint8_t)(mb >> 16); tmp[n++] = (uint8_t)(mb >> 24);
    }
    const uint32_t c = crc32_update(0, tmp, n);
    tmp[n++] = (uint8_t)c; tmp[n++] = (uint8_t)(c >> 8); tmp[n++] = (uint8_t)(c >> 16); tmp[n++] = (uint8_t)(c >> 24);
    if (cap < n) return 0;
    memcpy(buf, tmp, n);
    return n;
}

namespace {

bool stored_text(const uint8_t* b, size_t end, size_t* i, char* dst, size_t cap) {
    size_t l = 0;
    while (*i + l < end && b[*i + l] != 0) ++l;
    if (*i + l >= end || l + 1 > cap) return false;
    memcpy(dst, b + *i, l);
    dst[l] = '\0';
    *i += l + 1;
    return true;
}

/* The stored fields of a stream, written as the description a bus would have carried, so that they go through the same
 * checks.  false if the record is cut or does not fit `cap`. */
bool rebuilt_description(const uint8_t* b, size_t end, char* json, size_t cap) {
    size_t i = 7;
    char id[kMvIdMax], where[kMvUrlMax];
    if ((b[5] != 1 && b[5] != 2) || !stored_text(b, end, &i, id, sizeof id) || !stored_text(b, end, &i, where, sizeof where)) return false;
    if (i + 10 != end) return false;
    const unsigned w = (unsigned)b[i] | ((unsigned)b[i + 1] << 8), h = (unsigned)b[i + 2] | ((unsigned)b[i + 3] << 8);
    const unsigned r = (unsigned)b[i + 4] | ((unsigned)b[i + 5] << 8);
    const unsigned long mb = (unsigned long)b[i + 6] | ((unsigned long)b[i + 7] << 8) | ((unsigned long)b[i + 8] << 16) | ((unsigned long)b[i + 9] << 24);
    char num[128];
    BusJsonText t(json, cap);
    t.lit(b[6] ? "{\"schema\":\"composeio.media/1\",\"live\":true,\"variants\":[{\"id\":\""
               : "{\"schema\":\"composeio.media/1\",\"live\":false,\"variants\":[{\"id\":\"");
    t.esc(id);
    snprintf(num, sizeof num, "\",\"codec\":\"jpeg\",\"width\":%u,\"height\":%u,\"max_fps\":%u.%02u,\"max_frame_bytes\":%lu,\"transport\":",
             w, h, r / 100, r % 100, mb);
    t.lit(num);
    t.lit(b[5] == 2 ? "{\"kind\":\"bus\",\"lane\":\"" : "{\"kind\":\"http-mjpeg\",\"url\":\"");
    t.esc(where);
    t.lit("\"}}],\"updated_at\":0}");
    const int len = t.finish();
    return len > 0 && (size_t)len < cap;
}

}  // namespace

bool mv_desc_unpack(const uint8_t* b, size_t n, const MvEnvelope& env, MvDescriptor& out, bool* present) {
    MvParseWork work;
    return mv_desc_unpack(b, n, env, out, present, work);
}

bool mv_desc_unpack(const uint8_t* b, size_t n, const MvEnvelope& env, MvDescriptor& out, bool* present, MvParseWork& work) {
    out = kEmpty;
    if (present) *present = false;
    if (!b || n < 9 || memcmp(b, "MVD3", 4) != 0) return false;
    const uint32_t want = crc32_update(0, b, n - 4);
    const uint32_t got = (uint32_t)b[n - 4] | ((uint32_t)b[n - 3] << 8) | ((uint32_t)b[n - 2] << 16) | ((uint32_t)b[n - 1] << 24);
    if (want != got) return false;
    if (b[4] == 0) return n == 9;
    if (b[4] == 2) {
        if (n != 9) return false;
        if (present) *present = true;
        return true;
    }
    if (b[4] != 1 || n < 9 + 8) return false;
    if (!rebuilt_description(b, n - 4, work.text, sizeof work.text)) return false;
    if (mv_desc_parse(work.text, strlen(work.text), env, out, work) != MvDescStatus::Ok) { out = kEmpty; return false; }
    if (present) *present = true;
    return true;
}

/* ------------------------------------------------------------------ */
/* The keeper                                                          */
/* ------------------------------------------------------------------ */
MvDescEvent MvDescKeeper::on_bus(const char* text) {
    MvDescriptor& n = _work.d;
    const MvDescStatus st = mv_desc_parse(text, text ? strnlen(text, kMvDescMax + 1) : 0, _env, n, _work);
    MvGuard g(_lock);
    _bus_spoke = true;
    switch (st) {
    case MvDescStatus::Bad:
        ++_bad;
        return MvDescEvent::Bad;
    case MvDescStatus::Gone:
        if (!_present) return MvDescEvent::Same;
        _present = false;
        _d = kEmpty;
        ++_gen; ++_changes;
        _store_dirty = true;
        return MvDescEvent::Gone;
    case MvDescStatus::Unsupported:
        if (_present && !_d.supported) return MvDescEvent::Same;
        _d = n;
        _present = true;
        ++_gen; ++_changes;
        _store_dirty = true;
        return MvDescEvent::Unsupported;
    case MvDescStatus::Ok:
        break;
    }
    bool flipped = false;                                              /* the same stream, `live` changed */
    if (_present && _d.supported && mv_desc_same_feed(_d, n)) {
        _d.rate = n.rate;                                              /* information only: nothing restarts */
        if (_d.live == n.live) return MvDescEvent::Same;
        _d.live = n.live;
        flipped = true;
    } else {
        _d = n;
    }
    _present = true;
    ++_gen; ++_changes;
    _store_dirty = true;
    if (!n.live) return MvDescEvent::Stopped;
    return flipped ? MvDescEvent::Resumed : MvDescEvent::Changed;
}

bool MvDescKeeper::load_stored(const uint8_t* buf, size_t n) {
    MvDescriptor& d = _work.d;
    bool present = false;
    if (!mv_desc_unpack(buf, n, _env, d, &present, _work)) return false;
    MvGuard g(_lock);
    if (_bus_spoke) return false;
    if (present) {
        _d = d;
        _present = true;
        ++_gen;
    }
    return true;
}

bool MvDescKeeper::present() const { MvGuard g(_lock); return _present; }
bool MvDescKeeper::supported() const { MvGuard g(_lock); return _present && _d.supported; }
bool MvDescKeeper::running() const { MvGuard g(_lock); return _present && _d.supported && _d.live; }
uint32_t MvDescKeeper::generation() const { MvGuard g(_lock); return _gen; }
bool MvDescKeeper::snapshot(MvDescriptor& d, uint32_t& gen) const {
    MvGuard g(_lock);
    gen = _gen;
    if (!_present) return false;
    d = _d;
    return true;
}

uint32_t MvDescKeeper::bad_count() const { MvGuard g(_lock); return _bad; }
uint32_t MvDescKeeper::changes() const { MvGuard g(_lock); return _changes; }
bool MvDescKeeper::bus_has_spoken() const { MvGuard g(_lock); return _bus_spoke; }

bool MvDescKeeper::take_store(uint8_t* buf, size_t cap, size_t* n) {
    MvGuard g(_lock);
    if (!_store_dirty) return false;
    const size_t k = mv_desc_pack(_present ? &_d : nullptr, buf, cap);
    if (!k) return false;
    _store_dirty = false;
    if (n) *n = k;
    return true;
}

/* ------------------------------------------------------------------ */
/* Slots                                                               */
/* ------------------------------------------------------------------ */
MvSlots::MvSlots(uint8_t* b0, uint8_t* b1, uint8_t* b2, size_t cap, const MvLockOps* lock)
    : _n(b2 ? 3 : 2), _cap(cap), _lock(lock) {
    _b[0] = b0; _b[1] = b1; _b[2] = b2;
}

/* The user's side, lock held: a drop that the writer's side asked for is carried out here, where the user has
 * said it is done with the bytes it was given. */
void MvSlots::carry_out_drop() {
    if (!_drop_asked) return;
    _cur = -1;
    _drop_asked = false;
}

uint8_t* MvSlots::begin_write() {
    MvGuard g(_lock);
    if (_writing >= 0) { ++_s.aborted; _writing = -1; }
    int pick = -1;
    for (int i = 0; i < _n; ++i)
        if (i != _cur && i != _ready) { pick = i; break; }
    if (pick < 0) {                                  /* only the one in use and a finished one: the finished one goes */
        for (int i = 0; i < _n; ++i)
            if (i != _cur) { pick = i; break; }
        _ready = -1;
        ++_s.replaced;
    }
    _writing = pick;
    return _b[pick];
}

void MvSlots::end_write(size_t len, bool ok, const MvFrameInfo* info) {
    MvGuard g(_lock);
    if (_writing < 0) return;
    if (ok) {
        if (_ready >= 0) ++_s.replaced;
        _ready = _writing;
        _len[_ready] = len;
        _info[_ready] = info ? *info : MvFrameInfo();
        ++_s.written;
    } else {
        ++_s.aborted;
    }
    _writing = -1;
}

void MvSlots::ask_drop() {
    MvGuard g(_lock);
    if (_ready >= 0) { _ready = -1; ++_s.replaced; }
    if (_cur >= 0) _drop_asked = true;               /* the user may be reading it: not ours to free */
}

bool MvSlots::adopt() {
    MvGuard g(_lock);
    carry_out_drop();
    if (_ready < 0) return false;
    _cur = _ready;
    _ready = -1;
    ++_s.adopted;
    return true;
}

const uint8_t* MvSlots::current(size_t* len) {
    MvGuard g(_lock);
    carry_out_drop();
    if (_cur < 0) return nullptr;
    if (len) *len = _len[_cur];
    return _b[_cur];
}

bool MvSlots::current_info(MvFrameInfo* out) const {
    MvGuard g(_lock);
    if (_cur < 0 || _drop_asked) return false;
    if (out) *out = _info[_cur];
    return true;
}

bool MvSlots::adopt_checked(CheckFn check, void* user) {
    MvGuard g(_lock);
    carry_out_drop();
    if (_ready < 0) return false;
    if (check && !check(user, _b[_ready], _len[_ready])) {
        _ready = -1;
        ++_s.rejected;
        return false;
    }
    _cur = _ready;
    _ready = -1;
    ++_s.adopted;
    return true;
}

bool MvSlots::ready() const { MvGuard g(_lock); return _ready >= 0; }
void MvSlots::drop_current() { MvGuard g(_lock); _cur = -1; _drop_asked = false; }
void MvSlots::drop_ready() {
    MvGuard g(_lock);
    if (_ready >= 0) { _ready = -1; ++_s.replaced; }
}
MvSlotStats MvSlots::stats() const { MvGuard g(_lock); return _s; }

/* ------------------------------------------------------------------ */
/* JPEG header look and the intake                                     */
/* ------------------------------------------------------------------ */
bool mv_jpeg_size(const uint8_t* d, size_t n, int* w, int* h, bool* progressive) {
    if (progressive) *progressive = false;
    if (!d || n < 4 || d[0] != 0xFF || d[1] != 0xD8) return false;
    size_t i = 2;
    while (i + 4 <= n) {
        if (d[i] != 0xFF) return false;
        const uint8_t m = d[i + 1];
        if (m == 0xFF) { ++i; continue; }                              /* fill byte */
        if (m == 0xD8 || (m >= 0xD0 && m <= 0xD7) || m == 0x01) { i += 2; continue; }
        const size_t seg = ((size_t)d[i + 2] << 8) | d[i + 3];
        if (seg < 2 || i + 2 + seg > n) return false;
        if (m == 0xC0 || m == 0xC1 || m == 0xC2) {
            if (seg < 8) return false;
            if (w) *w = (d[i + 7] << 8) | d[i + 8];
            if (h) *h = (d[i + 5] << 8) | d[i + 6];
            if (progressive) *progressive = (m == 0xC2);
            return m != 0xC2;
        }
        if (m == 0xDA) return false;                                   /* scan before a frame header */
        i += 2 + seg;
    }
    return false;
}

bool mv_jpeg_check(const uint8_t* d, size_t n, int w, int h) {
    int pw = 0, ph = 0;
    if (!d || n < 4 || d[n - 2] != 0xFF || d[n - 1] != 0xD9) return false;
    if (!mv_jpeg_size(d, n, &pw, &ph, nullptr)) return false;
    return pw == w && ph == h;
}

void MvIntake::end(const MvFrameInfo& info, size_t len, bool ok) {
    _slots->end_write(len, ok, &info);
    if (!ok) { ++_refused; return; }
    ++_received;
    _last_seq = info.sequence;
    _last_arrival = info.arrived_ms;
    _last_capture = info.capture_time;
    if (_wake) _wake(_wake_user);
}

bool MvIntake::deliver(const uint8_t* jpeg, size_t len, const MvFrameInfo& info) {
    if (!jpeg || len < 4 || len > _slots->capacity() || jpeg[0] != 0xFF || jpeg[1] != 0xD8 ||
        jpeg[len - 2] != 0xFF || jpeg[len - 1] != 0xD9) {
        ++_refused;
        return false;
    }
    size_t cap = 0;
    uint8_t* b = begin(&cap);
    memcpy(b, jpeg, len);
    end(info, len, true);
    return true;
}

/* ------------------------------------------------------------------ */
/* Lane                                                                */
/* ------------------------------------------------------------------ */
void MvLane::set_link(bool up, uint32_t now) {
    if (up == _link) return;
    _link = up;
    _link_since = now;
    if (up) _epoch = now;                       /* "no picture" counts from the moment the link is back */
}

void MvLane::set_descriptor(bool present, bool supported, uint32_t now) {
    if (present == _present && supported == _supported) return;
    _present = present;
    _supported = supported;
    _epoch = now;
}

void MvLane::set_live(bool live, uint32_t now) {
    if (live == _live) return;
    _live = live;
    _live_since = now;
    if (live) _epoch = now;                     /* the wait for a first picture starts again */
}

void MvLane::new_feed(uint32_t now) { _epoch = now; }

void MvLane::picture_good(uint32_t now) {
    _last_good = now;
    _ever_good = true;
}

void MvLane::picture_adopted(uint32_t now) { _last_adopt = now; _adopt_valid = true; }
void MvLane::picture_bad(uint32_t now) { _last_bad = now; _bad_valid = true; }

void MvLane::set_bus_ok(bool ok, uint32_t now) {
    if (!ok && _bus_ok) _bus_bad_since = now;
    _bus_ok = ok;
}

MvLaneView MvLane::view(uint32_t now) const {
    MvLaneView v;
    if (!_link) {
        v.kind = MvLaneKind::NoWifi; v.black = true; v.secs = (now - _link_since) / 1000u;
        return v;
    }
    if (!_present) { v.kind = MvLaneKind::NoBus; v.black = true; return v; }
    if (!_supported) { v.kind = MvLaneKind::Unsupported; v.black = true; return v; }
    if (!_live) {                                   /* the producer says the stream is not running: no source runs */
        v.kind = MvLaneKind::NoSignal; v.black = true; v.secs = (now - _live_since) / 1000u;
        return v;
    }
    const bool good_since_epoch = _ever_good && (int32_t)(_last_good - _epoch) >= 0;
    const uint32_t ref = good_since_epoch ? _last_good : _epoch;
    const uint32_t elapsed = now - ref;
    /* A picture was taken a moment ago, since the last good one, and has not failed: it is being decoded
     * and drawn now.  This is what lets the screen come back from NO SIGNAL; a source that only delivers
     * pictures that cannot be decoded gets no such credit (picture_bad ends it). */
    const bool recovering = _adopt_valid && (int32_t)(_last_adopt - _epoch) >= 0 &&
                            (int32_t)(_last_adopt - ref) > 0 && (now - _last_adopt) < _after &&
                            !(_bad_valid && (int32_t)(_last_bad - _last_adopt) >= 0);
    if (elapsed >= _after && !recovering) {
        v.kind = MvLaneKind::NoSignal; v.black = true; v.secs = elapsed / 1000u;
        return v;
    }
    if (!good_since_epoch && !recovering) { v.kind = MvLaneKind::Starting; v.black = true; return v; }
    if (!good_since_epoch) { v.kind = MvLaneKind::Starting; v.black = false; return v; }
    v.kind = MvLaneKind::Live;
    v.black = false;
    v.bus_note = !_bus_ok && (now - _bus_bad_since) >= _grace;
    return v;
}

void MvLane::words(const MvLaneView& v, char* out, size_t cap) {
    if (!cap) return;
    out[0] = '\0';
    switch (v.kind) {
    case MvLaneKind::NoWifi: snprintf(out, cap, "NO WI-FI %us", (unsigned)v.secs); break;
    case MvLaneKind::NoBus: snprintf(out, cap, "NO BUS"); break;
    case MvLaneKind::NoSignal: snprintf(out, cap, "NO SIGNAL %us", (unsigned)v.secs); break;
    case MvLaneKind::Unsupported: snprintf(out, cap, "UNSUPPORTED"); break;
    case MvLaneKind::Live: if (v.bus_note) snprintf(out, cap, "NO BUS"); break;
    case MvLaneKind::Starting: break;
    }
}

/* ------------------------------------------------------------------ */
/* Age                                                                 */
/* ------------------------------------------------------------------ */
void MvAge::on_glass(const MvFrameInfo& info, uint32_t glass_ms, double wall_now_s) {
    ++_s.pictures; ++_s.win_pictures;
    if (_have_last) {
        const uint32_t gap = glass_ms - _last_glass_ms;
        if (gap > _s.gap_max_ms) _s.gap_max_ms = gap;
        if (gap > _s.win_gap_max_ms) _s.win_gap_max_ms = gap;
    }
    _have_last = true; _last_glass_ms = glass_ms;
    const uint32_t lag = glass_ms - info.arrived_ms;
    bin(_lag_hist, lag);
    _s.lag_last_ms = lag; _s.lag_sum_ms += lag;
    if (lag > _s.lag_max_ms) _s.lag_max_ms = lag;
    if (lag < 80) ++_s.lag_under80;
    _s.last_known = false;
    if (wall_now_s < 0) { ++_s.no_clock; return; }
    if (info.capture_time < 0) { ++_s.no_capture; return; }
    const double age = wall_now_s - info.capture_time;
    if (age < -kSkewNegativeS || age > kSkewOverS) { ++_s.clock_skew; return; }
    const uint32_t ms = age <= 0 ? 0 : (uint32_t)(age * 1000.0 + 0.5);
    ++_s.known;
    _s.last_known = true; _s.last_ms = ms; _s.sum_ms += ms;
    if (ms > _s.max_ms) _s.max_ms = ms;
    if (ms < 80) ++_s.under80; else if (ms < 160) ++_s.under160; else if (ms < 320) ++_s.under320; else ++_s.over;
    bin(_age_hist, ms);
}

uint32_t MvAge::percentile(const uint32_t* h, uint32_t total, double p) {
    if (!total) return 0;
    uint32_t need = (uint32_t)(p * total + 0.999999);
    if (need < 1) need = 1;
    if (need > total) need = total;
    uint32_t seen = 0;
    for (uint32_t b = 0; b < kBins; ++b) { seen += h[b]; if (seen >= need) return (b + 1) * kBinMs; }
    return kBins * kBinMs;
}

/* ------------------------------------------------------------------ */
/* Backoff                                                             */
/* ------------------------------------------------------------------ */
uint32_t MvBackoff::next_ms() {
    uint32_t d = 250u << (_step < 5 ? _step : 5);
    if (d > kMaxMs) d = kMaxMs;
    if (_step < 1000) ++_step;
    return d;
}
