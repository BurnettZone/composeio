/* net_url.cpp -- see net_url.h. */
#include "net_url.h"

#include <cstring>

namespace {

bool is_digit(char c) { return c >= '0' && c <= '9'; }
bool is_alnum(char c) { return is_digit(c) || (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z'); }

/* One decimal part: "0", or 1 to 3 digits with no leading zero.  Returns the length read, 0 if there is none. */
size_t octet(const char* s, int* value) {
    if (!is_digit(s[0])) return 0;
    if (s[0] == '0') { *value = 0; return 1; }
    size_t n = 0;
    int v = 0;
    while (n < 3 && is_digit(s[n])) { v = v * 10 + (s[n] - '0'); ++n; }
    *value = v;
    return n;
}

/* A dotted quad that fills exactly s[0..n).  The four parts go to p. */
bool dotted_quad(const char* s, size_t n, int p[4]) {
    size_t i = 0;
    for (int k = 0; k < 4; ++k) {
        if (k) {
            if (i >= n || s[i] != '.') return false;
            ++i;
        }
        const size_t len = octet(s + i, &p[k]);
        if (!len || i + len > n) return false;
        i += len;
    }
    return i == n;
}

bool label_ok(const char* s, size_t n) {
    if (n < 1 || n > 63 || !is_alnum(s[0]) || !is_alnum(s[n - 1])) return false;
    for (size_t i = 0; i < n; ++i)
        if (!is_alnum(s[i]) && s[i] != '-') return false;
    return true;
}

bool mdns_name(const char* s, size_t n) {
    size_t start = 0;
    int labels = 0;
    bool last_is_local = false;
    for (size_t i = 0; i <= n; ++i) {
        if (i < n && s[i] != '.') continue;
        if (!label_ok(s + start, i - start)) return false;
        last_is_local = (i - start == 5 && !memcmp(s + start, "local", 5));
        ++labels;
        start = i + 1;
    }
    return labels >= 2 && last_is_local;
}

bool in_ranges(const int p[4]) {
    const int a = p[0], b = p[1];
    return a == 10 || a == 127 || (a == 172 && b >= 16 && b <= 31) || (a == 192 && b == 168) || (a == 169 && b == 254);
}

}  // namespace

bool net_address_allowed(const char* text) {
    int p[4];
    if (!text || !dotted_quad(text, strlen(text), p)) return false;
    for (int k = 0; k < 4; ++k)
        if (p[k] > 255) return false;
    return in_ranges(p);
}

bool net_is_mdns_name(const char* host) { return host && mdns_name(host, strlen(host)); }

bool net_parse_http_url(const char* url, NetHttpUrl* out) {
    if (!url || strncmp(url, "http://", kNetHttpHostOffset) != 0) return false;
    const char* host = url + kNetHttpHostOffset;
    const char* e = host;
    while (*e && !strchr("/:?#@\\", *e) && (unsigned char)*e > ' ' && *e != 0x7f) ++e;   /* the host: up to a delimiter */
    const size_t host_len = (size_t)(e - host);
    if (!host_len) return false;
    NetHttpUrl r;
    r.host_len = host_len;
    int p[4];
    r.numeric = dotted_quad(host, host_len, p);
    if (r.numeric) {
        for (int k = 0; k < 4; ++k)
            if (p[k] > 255) return false;
    } else if (!mdns_name(host, host_len)) {
        return false;
    }
    if (*e == ':') {
        ++e;
        int digits = 0;
        long v = 0;
        while (is_digit(*e) && digits < 5) { v = v * 10 + (*e - '0'); ++e; ++digits; }
        if (!digits || v < 1 || v > 65535) return false;
        r.port = (uint16_t)v;
    }
    if (*e != '/') return false;
    r.path_off = (size_t)(e - url);
    for (; *e; ++e) {
        const unsigned char c = (unsigned char)*e;
        if (c <= ' ' || c > '~' || c == '#' || c == '@' || c == '\\') return false;
    }
    if (out) *out = r;
    return true;
}
