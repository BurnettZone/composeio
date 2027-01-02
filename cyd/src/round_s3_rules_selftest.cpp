/* Host test for the round-S3 board decisions (env native_round_s3_rules): include/round_s3_rules.h and the init table. */
#include "round_s3_rules.h"
#include "round_s3_gc9b72_init.h"

#include <cmath>
#include <cstdio>
#include <cstring>
#include <vector>
#include <cstdint>

static int fails = 0;
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++fails; } } while (0)

using namespace round_s3;

/* ---- the round glass: every row against a floating-point circle, for the real panel and for other sizes ---- */
static void test_row_spans() {
    for (int dia : {2, 3, 5, 7, 8, 13, 25, 65, 85, 100, 359, 360, 361}) {   /* 5, 13, 25, 65, 85: some rows end exactly on the circle */
        for (int y = 0; y < dia; ++y) {
            const RowSpan s = row_span(y, dia);
            int first = -1, last = -1, count = 0;
            for (int x = 0; x < dia; ++x) {
                const double dx = x + 0.5 - dia / 2.0, dy = y + 0.5 - dia / 2.0;
                if (dx * dx + dy * dy <= dia / 2.0 * dia / 2.0 + 1e-9) { if (first < 0) first = x; last = x; ++count; }
            }
            if (first < 0) { CHECK(s.n == 0); continue; }
            CHECK(count == last - first + 1);                /* a row's visible pixels are one run */
            CHECK(s.x0 == first && s.n == count);
            CHECK(s.x0 + s.n + s.x0 == dia);                 /* the run is centred: the circle is symmetric */
        }
    }
    CHECK(row_span(0, kRoundS3Dia).n > 0 && row_span(0, kRoundS3Dia).n < 60);       /* top row: a short chord */
    CHECK(row_span(180, kRoundS3Dia).x0 == 0 && row_span(180, kRoundS3Dia).n == 360);   /* the middle rows are full width */
    CHECK(row_span(179, kRoundS3Dia).n == 360);
    long visible = 0;
    for (int y = 0; y < kRoundS3Dia; ++y) visible += row_span(y, kRoundS3Dia).n;
    CHECK(visible > 100000 && visible < 102000);             /* pi/4 of 129600 is 101788 */
}

/* ---- the window of a band ---- */
static void test_band_windows() {
    std::vector<RowSpan> sp(kRoundS3Dia);
    for (int y = 0; y < kRoundS3Dia; ++y) sp[y] = row_span(y, kRoundS3Dia);
    for (int y0 = 0; y0 < kRoundS3Dia; y0 += 16) {
        const int y1 = y0 + 15 < kRoundS3Dia ? y0 + 15 : kRoundS3Dia - 1;
        const Window w = band_window(sp.data(), y0, y1, kRoundS3Dia);
        int lo = kRoundS3Dia, hi = 0;
        for (int y = y0; y <= y1; ++y) { lo = lo < sp[y].x0 ? lo : sp[y].x0; hi = hi > sp[y].x0 + sp[y].n ? hi : sp[y].x0 + sp[y].n; }
        CHECK(w.lo == lo && w.hi == hi);
        CHECK(w.lo >= 0 && w.hi <= kRoundS3Dia && w.hi > w.lo);
        for (int y = y0; y <= y1; ++y) CHECK(w.lo <= sp[y].x0 && sp[y].x0 + sp[y].n <= w.hi);   /* every visible pixel is inside */
    }
    const Window top = band_window(sp.data(), 0, 15, kRoundS3Dia);
    const Window mid = band_window(sp.data(), 176, 191, kRoundS3Dia);
    CHECK(top.hi - top.lo < 200 && mid.hi - mid.lo == 360);  /* the top band is much narrower than the middle one */
    const RowSpan none[2] = {{0, 0}, {0, 0}};
    const Window e = band_window(none, 0, 1, 2);
    CHECK(e.hi <= e.lo);                                     /* no visible row: nothing to send */
}

/* ---- bands and frames ---- */
static void test_bands() {
    CHECK(band_valid(0, 15, 360) && band_valid(344, 359, 360) && band_valid(5, 5, 360));
    CHECK(!band_valid(-1, 5, 360) && !band_valid(6, 5, 360) && !band_valid(0, 360, 360) && !band_valid(360, 360, 360));
    CHECK(is_frame_start(0) && !is_frame_start(16));
    CHECK(is_frame_end(359, 360) && !is_frame_end(358, 360) && !is_frame_end(360, 360));
}

/* ---- the order rows are copied: top row first, row by row, each from the window's left edge, pieces of at most piece_max ---- */
static void test_copy_order() {
    /* a window of w pixels, `rows` rows, pieces of up to piece_max bytes: 14,400 is the board's buffer (one piece per band);
     * smaller ones cut a row in the middle, which the board never needs but a larger window or a smaller buffer would. */
    for (size_t piece_max : {size_t(14400), size_t(1000), size_t(721), size_t(7), size_t(2)}) {
        for (int w : {1, 2, 17, 100, 180, 359, 360}) {
            for (int rows : {1, 3, 16, 20}) {
                const size_t rb = (size_t)w * 2, total = rb * rows;
                std::vector<size_t> seen;                    /* (row, col) of every byte, in the order they are copied */
                size_t sent = 0; int pieces = 0;
                while (sent < total) {
                    const size_t n = piece_len(total, sent, piece_max);
                    CHECK(n > 0 && n <= piece_max);
                    size_t done = 0, pos = sent;
                    while (done < n) {
                        const Copy c = copy_at(pos, rb, n - done);
                        CHECK(c.len > 0 && c.col + c.len <= rb && c.len <= n - done);   /* a copy never crosses the end of a row */
                        for (size_t k = 0; k < c.len; ++k) seen.push_back(c.row * rb + c.col + k);
                        done += c.len; pos += c.len;
                    }
                    sent += n; ++pieces;
                }
                CHECK(seen.size() == total);
                for (size_t i = 0; i < seen.size(); ++i) if (seen[i] != i) { CHECK(seen[i] == i); break; }   /* row-major, none twice */
                CHECK(pieces == (int)((total + piece_max - 1) / piece_max));
            }
        }
    }
    CHECK(piece_len(100, 0, 40) == 40 && piece_len(100, 80, 40) == 20 && piece_len(100, 100, 40) == 0);
}

/* ---- backlight ---- */
static void test_backlight() {
    CHECK(kRoundS3BlMax == 128 && kRoundS3BlDefault <= kRoundS3BlMax);
    for (int r = 0; r <= 255; ++r) {
        const int d = backlight_duty(r, kRoundS3BlMax);
        CHECK(d >= 0 && d <= kRoundS3BlMax);                 /* never above the limit, whatever is asked */
        CHECK(r <= kRoundS3BlMax ? d == r : d == kRoundS3BlMax);
        if (r) CHECK(d >= backlight_duty(r - 1, kRoundS3BlMax));   /* monotonic */
    }
    CHECK(backlight_duty(-5, 128) == 0 && backlight_duty(255, 100) == 100);
    CHECK(backlight_percent(0) == 0 && backlight_percent(255) == 100 && backlight_percent(kRoundS3BlMax) == 50);
    CHECK(backlight_percent(backlight_duty(255, kRoundS3BlMax)) == 50);   /* the stated limit: half */
}

/* ---- tearing-effect line ---- */
static void test_te() {
    CHECK(te_period_us(5, 1000, 1000 + 4 * 16667) == 16667);            /* 60 Hz */
    CHECK(te_period_us(2, 0, 1000000) == 1000000);                        /* 1 Hz is the slowest accepted */
    CHECK(te_period_us(2, 0, 1000001) == 0);                              /* slower than 1 Hz */
    CHECK(te_period_us(2, 0, 4167) == 4167);                              /* about 240 Hz */
    CHECK(te_period_us(2, 0, 4000) == 0);                                 /* faster than 240 Hz: noise */
    CHECK(te_period_us(1, 0, 16667) == 0 && te_period_us(0, 0, 0) == 0);  /* one edge is no line */
    CHECK(te_period_us(5, 100, 100) == 0 && te_period_us(5, 200, 100) == 0);
}

/* ---- Wi-Fi buffers ---- */
static void test_wifi_buffers() {
    const WifiBuffers with = wifi_buffers(true), without = wifi_buffers(false);
    CHECK(wifi_buffers_ok(with) && wifi_buffers_ok(without));
    CHECK(with.static_rx == 16 && with.dynamic_rx == 48 && with.dynamic_tx == 32 && with.rx_ba_win == 16);
    CHECK(without.static_rx == 4 && without.dynamic_rx == 8 && without.dynamic_tx == 8 && without.rx_ba_win == 4);
    CHECK(!wifi_buffers_ok(WifiBuffers{4, 8, 8, 9}));                     /* block-ack window above the dynamic buffers */
    CHECK(!wifi_buffers_ok(WifiBuffers{0, 8, 8, 4}));
    CHECK(wifi_buffers_ok(WifiBuffers{4, 8, 8, 8}));
}

/* ---- when a push may happen, and the count of transfers ---- */
static void test_push_gate() {
    for (int m = 0; m < 8; ++m) {
        const bool r = m & 1, b = m & 2, l = m & 4;
        CHECK(push_allowed(r, b, l) == (m == 7));                         /* any one missing: no push */
    }
    CHECK(push_allowed(true, true, true) && !push_allowed(true, false, true) && !push_allowed(false, true, true) &&
          !push_allowed(true, true, false));
}

static void test_send_count() {
    SendCount c = {0, 0};
    CHECK(all_done(c) && in_flight(c) == 0 && slot_free(c, 16));
    c = after_queue(c, true);
    CHECK(c.sent == 1 && c.reaped == 0 && in_flight(c) == 1 && !all_done(c));
    c = after_queue(c, false);                                            /* refused: not counted, so nothing waits for it */
    CHECK(c.sent == 1 && in_flight(c) == 1);
    c = after_reap(c, false);                                             /* a result that did not come back: not counted */
    CHECK(c.reaped == 0 && in_flight(c) == 1);
    c = after_reap(c, true);
    CHECK(c.reaped == 1 && all_done(c));
    SendCount only_refused = {0, 0};
    for (int i = 0; i < 40; ++i) only_refused = after_queue(only_refused, false);
    CHECK(all_done(only_refused) && slot_free(only_refused, 16));         /* a queue that refuses everything never fills up */
    /* slots */
    SendCount f = {16, 0};
    CHECK(!slot_free(f, 16) && slot_free(after_reap(f, true), 16) && !slot_free(SendCount{17, 1}, 16) && slot_free(SendCount{17, 2}, 16));
    /* a bounce buffer: free when the transfer that last used it has come back */
    CHECK(buffer_free(SendCount{0, 0}, 0));                               /* never used */
    CHECK(!buffer_free(SendCount{5, 4}, 5) && buffer_free(SendCount{5, 5}, 5) && buffer_free(SendCount{9, 6}, 5));
    /* the counters wrap: the same answers just before and after 2^32 */
    CHECK(!buffer_free(SendCount{3, 0xFFFFFFFEu}, 2));                    /* use number 2 (after the wrap) is still in flight */
    CHECK(buffer_free(SendCount{3, 2}, 2) && buffer_free(SendCount{3, 3}, 2));
    CHECK(buffer_free(SendCount{0xFFFFFFFFu, 0xFFFFFFFFu}, 0xFFFFFFFEu));
    CHECK(in_flight(SendCount{2, 0xFFFFFFFEu}) == 4 && !slot_free(SendCount{2, 0xFFFFFFF2u}, 16) && slot_free(SendCount{2, 0xFFFFFFF3u}, 16));
    CHECK(after_queue(SendCount{0xFFFFFFFFu, 0xFFFFFFF0u}, true).sent == 0 && in_flight(after_queue(SendCount{0xFFFFFFFFu, 0xFFFFFFF0u}, true)) == 16);
    CHECK(after_reap(SendCount{1, 0xFFFFFFFFu}, true).reaped == 0 && all_done(SendCount{0, 0xFFFFFFFFu}) == false);
}

/* ---- settings ---- */
static void test_settings() {
    CHECK(wifi_ssid_ok("a") && wifi_ssid_ok("0123456789012345678901234567890x"));   /* 32 characters */
    CHECK(!wifi_ssid_ok("") && !wifi_ssid_ok("   ") && !wifi_ssid_ok("0123456789012345678901234567890xy"));
    CHECK(wifi_pass_ok("12345678") && wifi_pass_ok("0123456789012345678901234567890123456789012345678901234567890xx"));   /* 63 */
    CHECK(!wifi_pass_ok("") && !wifi_pass_ok("1234567") && !wifi_pass_ok("0123456789012345678901234567890123456789012345678901234567890xxy"));
    CHECK(store_url_ok("http://192.0.2.10:8420") && store_url_ok("https://example.org"));
    CHECK(!store_url_ok("") && !store_url_ok("http://") && !store_url_ok("192.0.2.10") && !store_url_ok("mqtt://192.0.2.10"));
    CHECK(broker_uri_ok("mqtt://192.0.2.10:1883") && broker_uri_ok("mqtts://example.org"));
    CHECK(!broker_uri_ok("") && !broker_uri_ok("mqtt://") && !broker_uri_ok("http://192.0.2.10") && !broker_uri_ok("192.0.2.10"));
    CHECK(text_len("") == 0 && text_len("abc") == 3);
}

/* ---- the init table: well formed, and the same bytes as the one it was copied from ---- */
static void test_init_table() {
    const uint8_t* t = round_s3_init::kGc9b72;
    const size_t len = sizeof(round_s3_init::kGc9b72);
    CHECK(init_table_ok(t, len, 64));
    CHECK(len == 302);                                       /* LovyanGFX 1.3.1, Panel_GC9B72, list0 */
    uint32_t sum = 0;                                        /* byte sum and FNV-1a of that list, worked out from the LovyanGFX file */
    uint32_t h = 2166136261u;
    for (size_t i = 0; i < len; ++i) { h ^= t[i]; h *= 16777619u; sum += t[i]; }
    CHECK(sum == 18759u);
    CHECK(h == 0x453c2e2au);
    /* walk it: the entries, the one delay, the terminator */
    size_t i = 0, entries = 0, delays = 0; bool saw_sleep_out = false, saw_display_on = false;
    for (;;) {
        const InitStep s = init_step(t, len, i, 64);
        CHECK(!s.bad);
        if (s.bad || s.end) { CHECK(s.end && s.next == i); break; }
        ++entries; if (s.has_delay) { ++delays; CHECK(s.cmd == 0x11 && s.delay_ms == 120); }
        if (s.cmd == 0x11) saw_sleep_out = true;
        if (s.cmd == 0x29) { saw_display_on = true; CHECK(saw_sleep_out); }   /* display on only after sleep out */
        i = s.next;
    }
    CHECK(i + 2 == len);                                     /* the terminator is the last pair */
    CHECK(entries == 61 && delays == 1 && saw_display_on);
    /* wrong tables */
    CHECK(!init_table_ok(t, len - 1, 64));                   /* cut: no terminator */
    CHECK(!init_table_ok(t, len - 2, 64));
    const uint8_t cut[] = {0x6E, 32, 0x0B, 0xFF, 0xFF};      /* says 32 arguments, has 1 */
    CHECK(!init_table_ok(cut, sizeof cut, 64));
    CHECK(init_step(cut, sizeof cut, 0, 64).bad);            /* the entry itself runs past the end */
    const uint8_t big[] = {0x6E, 5, 1, 2, 3, 4, 5, 0xFF, 0xFF};
    CHECK(init_table_ok(big, sizeof big, 5) && !init_table_ok(big, sizeof big, 4));   /* more arguments than the buffer */
    const uint8_t nodelay[] = {0x11, 0x80, 0xFF, 0xFF};      /* delay flag, delay byte missing before the end */
    CHECK(!init_table_ok(nodelay, sizeof nodelay - 1, 64));
    const uint8_t long_delay[] = {0x11, 0x80, 255, 0xFF, 0xFF};
    CHECK(init_step(long_delay, sizeof long_delay, 0, 64).delay_ms == 500);   /* 255 means 500 ms */
}

int main() {
    test_row_spans(); test_band_windows(); test_bands(); test_copy_order(); test_backlight(); test_te();
    test_wifi_buffers(); test_push_gate(); test_send_count(); test_settings(); test_init_table();
    printf(fails ? "round_s3_rules: %d FAILED\n" : "round_s3_rules: all pass\n", fails);
    return fails ? 1 : 0;
}
