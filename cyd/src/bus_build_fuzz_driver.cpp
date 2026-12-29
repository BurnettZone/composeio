/*
 * bus_build_fuzz_driver.cpp -- the publish builder (bus_mqtt_build.h) as a filter, for python/scripts/bus_build_fuzz.py (env native_bus_build_fuzz).
 *
 * Each line on stdin is one publish: `type retain expiry seq ns val evt data src`.  type is the number of a BusMessageType, retain
 * is 0 or 1, expiry and seq are decimal, and each of the five texts is `-` for none or `x` followed by its bytes in hex (no byte 0).
 * Each line out is `OK x<hex of the message>` or `ERR <code>`: the builder's answer with room for 16 KB.  The script holds the
 * answers against Python's json and composebus.BusMessage.from_json and sorts every difference by rule.
 *
 *   pio run -e native_bus_build_fuzz && python3 python/scripts/bus_build_fuzz.py .pio/build/native_bus_build_fuzz/program [cases [seed]]
 */
#include "bus_mqtt_build.h"

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

static bool unhex(const char* s, std::string& out, bool& none) {
    none = false;
    if (s[0] == '-' && s[1] == '\0') { none = true; return true; }
    if (s[0] != 'x') return false;
    out.clear();
    for (const char* p = s + 1; *p; p += 2) {
        const int a = bus_hex_digit(p[0]), b = p[1] ? bus_hex_digit(p[1]) : -1;
        if (a < 0 || b < 0) return false;
        out.push_back((char)(a * 16 + b));
    }
    return true;
}

int main() {
    static char line[1 << 20];
    static char msg[1 << 14];
    while (fgets(line, sizeof line, stdin)) {
        char* f[9];
        int n = 0;
        for (char* t = strtok(line, " \n"); t && n < 9; t = strtok(nullptr, " \n")) f[n++] = t;
        if (n != 9) { printf("BAD\n"); continue; }
        std::string txt[5];
        bool none[5];
        bool ok = true;
        for (int i = 0; i < 5; i++) ok = ok && unhex(f[4 + i], txt[i], none[i]);
        if (!ok) { printf("BAD\n"); continue; }
        BusPublish m;
        m.type = (BusMessageType)atoi(f[0]);
        m.retain = atoi(f[1]) != 0;
        m.expiry_s = (uint32_t)strtoul(f[2], nullptr, 10);
        const unsigned long seq = strtoul(f[3], nullptr, 10);
        m.ns = none[0] ? nullptr : txt[0].c_str();
        m.val_json = none[1] ? nullptr : txt[1].c_str();
        m.evt = none[2] ? nullptr : txt[2].c_str();
        m.data_json = none[3] ? nullptr : txt[3].c_str();
        const char* src = none[4] ? "" : txt[4].c_str();
        const int r = bus_mqtt_publish_text(msg, sizeof msg, m, src, seq);
        if (r < 0 || !bus_fits(r, sizeof msg)) { printf("ERR %d\n", r < 0 ? r : 1); continue; }
        printf("OK x");
        for (int i = 0; i < r; i++) printf("%02x", (unsigned char)msg[i]);
        printf("\n");
    }
    return 0;
}
