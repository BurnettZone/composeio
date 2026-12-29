/*
 * bus_head_fuzz_driver.cpp -- the field finder of an incoming message (bus_json_value, bus_mqtt_json.h) as a filter, for
 * python/scripts/bus_head_fuzz.py (env native_bus_head_fuzz).
 *
 * Each line on stdin is one message text as hex (no byte 0).  Each line out has ten numbers: for src, type, scope, ns and
 * val in that order, the offset of the value the finder returns (-1 when it finds none), then the same five for the
 * reader this change replaced (the first match of the key anywhere in the text), kept here as the reference.
 *
 *   pio run -e native_bus_head_fuzz && python3 python/scripts/bus_head_fuzz.py .pio/build/native_bus_head_fuzz/program [cases [seed]]
 */
#include "bus_mqtt_json.h"

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>

/* the reader of main before this change: the first match of `"key"` and a colon anywhere, string literals skipped */
static const char* first_match_anywhere(const char* s, const char* key) {
    const size_t klen = strlen(key);
    const char* p = s;
    while ((p = strchr(p, '"')) != nullptr) {
        const char* k = p + 1;
        if (strncmp(k, key, klen) == 0 && k[klen] == '"') {
            const char* q = k + klen + 1;
            while (*q == ' ' || *q == '\t') q++;
            if (*q == ':') {
                q++;
                while (*q == ' ' || *q == '\t') q++;
                return q;
            }
        }
        p++;
        while (*p && *p != '"') {
            if (*p == '\\' && p[1]) p++;
            p++;
        }
        if (*p) p++;
    }
    return nullptr;
}

int main() {
    static char line[1 << 22];
    static const char* const keys[5] = { "src", "type", "scope", "ns", "val" };
    while (fgets(line, sizeof line, stdin)) {
        std::string text;
        for (const char* p = line; p[0] && p[1] && p[0] != '\n'; p += 2) {
            const int a = bus_hex_digit(p[0]), b = bus_hex_digit(p[1]);
            if (a < 0 || b < 0) break;
            text.push_back((char)(a * 16 + b));
        }
        long now[5], old[5];
        for (int i = 0; i < 5; i++) {
            const char* a = bus_json_value(text.c_str(), keys[i]);
            const char* b = first_match_anywhere(text.c_str(), keys[i]);
            now[i] = a ? (long)(a - text.c_str()) : -1;
            old[i] = b ? (long)(b - text.c_str()) : -1;
        }
        printf("%ld %ld %ld %ld %ld %ld %ld %ld %ld %ld\n", now[0], now[1], now[2], now[3], now[4], old[0], old[1], old[2], old[3], old[4]);
    }
    return 0;
}
