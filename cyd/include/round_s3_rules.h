/*
 * round_s3_rules.h -- the decisions of the round-S3 board that need no hardware, as plain functions, so a host test
 * can check them (env native_round_s3_rules, src/round_s3_rules_selftest.cpp).  The board profile
 * (src/boards/round_s3_gc9b72.cpp) and the build use these; nothing here includes a chip header.
 *
 *   - which pixels of a row are on the round glass, and the one window that covers a band
 *   - the order in which a band's rows are copied into the transfer buffers
 *   - how the panel's init table is read, and when it is malformed
 *   - which bands are valid, where a frame starts and ends
 *   - the backlight limit and the duty it maps to
 *   - how a tearing-effect line is judged present
 *   - the Wi-Fi driver buffer counts for a chip with and without PSRAM
 *   - the access point to prefer when several carry the same network name
 *   - the settings a build may not leave empty
 *
 * What only the board can show (colours, clipping at the rim, tearing, the backlight itself) is in
 * docs/board-bringup/round-s3.md.
 */
#ifndef ROUND_S3_RULES_H
#define ROUND_S3_RULES_H

#include <cstddef>
#include <cstdint>

#include "round_s3_panel.h"

namespace round_s3 {

/* ---- the round glass ---------------------------------------------------------------------------------------------- */

/* The visible pixels of one row: columns x0 .. x0+n-1, none when n == 0. */
struct RowSpan { int16_t x0; int16_t n; };

/* Pixel (x,y) of a panel of diameter `dia` is visible when its centre is inside the circle:
 * (2x+1-dia)^2 + (2y+1-dia)^2 <= dia^2, in integers. */
constexpr RowSpan row_span(int y, int dia) {
    const long dy = 2L * y + 1 - dia;
    const long rem = static_cast<long>(dia) * dia - dy * dy;
    if (rem < 0) return {0, 0};
    long u = 0;
    while ((u + 1) * (u + 1) <= rem) ++u;
    const long lo = (dia - 1 - u + 1) / 2;       /* smallest x with |2x+1-dia| <= u */
    const long hi = (dia - 1 + u) / 2;           /* largest such x */
    if (hi < lo) return {0, 0};
    return {static_cast<int16_t>(lo), static_cast<int16_t>(hi - lo + 1)};
}

/* One window, columns lo .. hi-1, as wide as the widest row of rows y0..y1; empty (hi <= lo) when no row shows a pixel. */
struct Window { int lo; int hi; };

constexpr Window band_window(const RowSpan* spans, int y0, int y1, int dia) {
    int lo = dia, hi = 0;
    for (int y = y0; y <= y1; ++y) {
        if (!spans[y].n) continue;
        if (spans[y].x0 < lo) lo = spans[y].x0;
        if (spans[y].x0 + spans[y].n > hi) hi = spans[y].x0 + spans[y].n;
    }
    return {lo, hi};
}

/* ---- bands and frames --------------------------------------------------------------------------------------------- */

/* A band is rows y_start..y_end of the panel. */
constexpr bool band_valid(int y_start, int y_end, int dia) { return y_start >= 0 && y_start <= y_end && y_end < dia; }
constexpr bool is_frame_start(int y_start) { return y_start == 0; }
constexpr bool is_frame_end(int y_end, int dia) { return y_end == dia - 1; }

/* The window of a band is sent as one stream of rows, top row first, each row's bytes from the window's left edge to its
 * right edge.  The stream is cut into pieces of at most `piece_max` bytes (the transfer buffer), and a piece is copied from
 * the band buffer row by row.  copy_at() says where the next copy comes from: byte `pos` of the stream, `left` bytes still
 * wanted for this piece, `row_bytes` per row of the window.  The source address of the copy is
 *   row * (band buffer row stride) + window_left * 2 + col. */
struct Copy { size_t row; size_t col; size_t len; };

constexpr Copy copy_at(size_t pos, size_t row_bytes, size_t left) {
    const size_t row = pos / row_bytes, col = pos % row_bytes;
    const size_t room = row_bytes - col;
    return {row, col, room < left ? room : left};
}

constexpr size_t piece_len(size_t total, size_t sent, size_t piece_max) {
    return total - sent < piece_max ? total - sent : piece_max;
}

/* ---- the init table ----------------------------------------------------------------------------------------------- */

/* The table is a list of entries: command, count, count argument bytes; bit 7 of the count says one more byte follows, a
 * delay in ms (255 means 500 ms).  The list ends with the pair 0xFF 0xFF.  Same format as LovyanGFX. */
struct InitStep {
    bool end;            /* the terminator was reached */
    bool bad;            /* the entry runs past the table or has more arguments than max_args */
    uint8_t cmd;
    size_t nargs;
    size_t args_at;      /* index of the first argument */
    bool has_delay;
    unsigned delay_ms;
    size_t next;         /* index of the following entry */
};

constexpr InitStep init_step(const uint8_t* t, size_t len, size_t i, size_t max_args) {
    InitStep s = {false, false, 0, 0, 0, false, 0, i};
    if (i + 1 >= len) { s.bad = true; return s; }              /* no terminator before the end */
    s.cmd = t[i];
    const uint8_t cnt = t[i + 1];
    if (s.cmd == 0xFF && cnt == 0xFF) { s.end = true; return s; }
    s.nargs = cnt & 0x7F;
    s.has_delay = (cnt & 0x80) != 0;
    s.args_at = i + 2;
    if (s.nargs > max_args || i + 2 + s.nargs + (s.has_delay ? 1 : 0) > len) { s.bad = true; return s; }
    if (s.has_delay) {
        const unsigned ms = t[i + 2 + s.nargs];
        s.delay_ms = ms == 255 ? 500 : ms;
    }
    s.next = i + 2 + s.nargs + (s.has_delay ? 1 : 0);
    return s;
}

/* True when the whole table can be walked to its terminator. */
constexpr bool init_table_ok(const uint8_t* t, size_t len, size_t max_args) {
    size_t i = 0;
    for (;;) {
        const InitStep s = init_step(t, len, i, max_args);
        if (s.bad) return false;
        if (s.end) return true;
        i = s.next;
    }
}

/* ---- backlight ---------------------------------------------------------------------------------------------------- */

/* The duty (0..255, 8 bit PWM) for a requested brightness: the request, but never above the limit. */
constexpr int backlight_duty(int requested, int limit) {
    if (requested < 0) return 0;
    return requested > limit ? limit : requested;
}

/* Duty as a percent of full scale, rounded to the nearest whole percent. */
constexpr int backlight_percent(int duty) { return (duty * 100 + 127) / 255; }

/* ---- tearing-effect line ------------------------------------------------------------------------------------------ */

/* A TE line counts as present when at least two rising edges were seen and the rate they give is 1 to 240 Hz.  `first_us`
 * and `last_us` are the times of the first and last rising edge.  Returns the period in microseconds, 0 for "no TE line". */
constexpr uint32_t te_period_us(int edges, int64_t first_us, int64_t last_us) {
    if (edges < 2 || last_us <= first_us) return 0;
    const int64_t period = (last_us - first_us) / (edges - 1);
    if (period < 1000000 / 240 || period > 1000000) return 0;
    return static_cast<uint32_t>(period);
}

/* ---- Wi-Fi driver buffers ----------------------------------------------------------------------------------------- */

struct WifiBuffers { uint8_t static_rx; uint8_t dynamic_rx; uint8_t dynamic_tx; uint8_t rx_ba_win; };

/* The driver's receive buffers are held until the application has read them, so their count caps the TCP window the
 * connection can use (sdkconfig.round_s3.defaults).  With PSRAM the larger numbers fit (the driver and lwip take their
 * memory from PSRAM first); without it the engine's small numbers stay, because the larger ones would take internal RAM
 * the picture buffers need. */
constexpr WifiBuffers wifi_buffers(bool psram) {
    return psram ? WifiBuffers{16, 48, 32, 16} : WifiBuffers{4, 8, 8, 4};
}

/* The driver refuses a block-ack window larger than its dynamic receive buffers. */
constexpr bool wifi_buffers_ok(const WifiBuffers& b) { return b.static_rx > 0 && b.rx_ba_win <= b.dynamic_rx; }

/* ---- access point choice ------------------------------------------------------------------------------------------ */

struct ApRecord { const char* ssid; int rssi_dbm; };

constexpr bool same_text(const char* a, const char* b) {
    while (*a && *a == *b) { ++a; ++b; }
    return *a == *b;
}

/* Of the access points a scan found, the one to join: among those with the wanted network name, the strongest signal
 * (the highest dBm); the first listed wins a tie.  A reading of 0 dBm or more is no reading and is skipped.  Returns the
 * index, or -1 when none fits.  The firmware leaves the choice to the Wi-Fi driver, told to scan every channel and sort by
 * signal (wifi.cpp, CXC_WIFI_CONNECT_STRONGEST); this is the rule that setting has to follow. */
constexpr int strongest_ap(const ApRecord* aps, size_t n, const char* ssid) {
    int best = -1;
    for (size_t i = 0; i < n; ++i) {
        if (!same_text(aps[i].ssid, ssid) || aps[i].rssi_dbm >= 0) continue;
        if (best < 0 || aps[i].rssi_dbm > aps[best].rssi_dbm) best = static_cast<int>(i);
    }
    return best;
}

/* ---- settings a build may not leave empty ------------------------------------------------------------------------- */

constexpr size_t text_len(const char* s) { size_t n = 0; while (s[n]) ++n; return n; }

constexpr bool starts_with(const char* s, const char* prefix) {
    while (*prefix) { if (*s != *prefix) return false; ++s; ++prefix; }
    return true;
}

constexpr bool has_blank_only(const char* s) {
    for (size_t i = 0; s[i]; ++i) if (s[i] != ' ' && s[i] != '\t') return false;
    return true;
}

/* A network name is 1 to 32 characters, not only blanks. */
constexpr bool wifi_ssid_ok(const char* s) { return text_len(s) >= 1 && text_len(s) <= 32 && !has_blank_only(s); }

/* A WPA2 passphrase is 8 to 63 characters (wifi.cpp asks for WPA2). */
constexpr bool wifi_pass_ok(const char* s) { return text_len(s) >= 8 && text_len(s) <= 63; }

/* An address that has a scheme and something after it. */
constexpr bool has_scheme(const char* s, const char* scheme) { return starts_with(s, scheme) && text_len(s) > text_len(scheme); }

constexpr bool store_url_ok(const char* s) { return has_scheme(s, "http://") || has_scheme(s, "https://"); }
constexpr bool broker_uri_ok(const char* s) { return has_scheme(s, "mqtt://") || has_scheme(s, "mqtts://"); }

}  // namespace round_s3

#endif /* ROUND_S3_RULES_H */
