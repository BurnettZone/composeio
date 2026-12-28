/*
 * boards/round_s3_gc9b72.cpp -- board profile: ESP32-S3 SuperMini class board
 * + GC9B72 360x360 round panel over SPI, no touch.
 *
 * A band-tier board like the classic CYD and the waveshare_c6 (the engine
 * renders 16-scanline bands into a small internal buffer, so no PSRAM is
 * needed or used for the picture), with three things that are new in the tree:
 *
 *  1. A round panel.  The visible area is the circle inscribed in the
 *     360x360 square; a band is sent as one window as wide as its widest row,
 *     so the roughly one fifth of the pixels outside the circle are (almost
 *     all) not sent.
 *  2. A banded, queued push: the band is copied into one of two internal DMA
 *     bounce buffers and queued; the call returns while the DMA is still
 *     running, so the CPU renders the next band during the transfer.  It
 *     drains lazily (when a buffer is reused, and at a frame start).
 *  3. TE pacing: a frame start (y_start == 0) waits for the panel's
 *     tearing-effect edge when a TE line is present (measured at init).
 *
 * Every number is in include/round_s3_panel.h; every decision that needs no
 * hardware is in include/round_s3_rules.h, with a host test.
 */

#include "board_profile.h"
#include "round_s3_display.h"
#include "round_s3_panel.h"
#include "round_s3_rules.h"
#include "round_s3_gc9b72_init.h"
#include "wifi_config.h"

#include <algorithm>
#include <cstring>

#include "driver/gpio.h"
#include "driver/ledc.h"
#include "driver/spi_master.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

/* The build stops, naming the setting, when one that the board cannot work without is empty or malformed.  The messages
 * never contain a value. */
static_assert(round_s3::wifi_ssid_ok(WIFI_SSID), "WIFI_SSID in wifi_config.h is empty or longer than 32 characters");
static_assert(round_s3::wifi_pass_ok(WIFI_PASS), "WIFI_PASS in wifi_config.h is not 8 to 63 characters");
static_assert(round_s3::store_url_ok(BUS_STORAGE_URL), "BUS_STORAGE_URL in wifi_config.h needs http:// or https:// and an address");
static_assert(round_s3::broker_uri_ok(MQTT_BROKER_URI), "MQTT_BROKER_URI in wifi_config.h needs mqtt:// or mqtts:// and an address");
static_assert(round_s3_init::kGc9b72[sizeof(round_s3_init::kGc9b72) - 1] == 0xFF, "the init table must end with 0xFF 0xFF");
static_assert(round_s3::init_table_ok(round_s3_init::kGc9b72, sizeof(round_s3_init::kGc9b72), 64), "the init table is malformed");
static_assert(kRoundS3BlDefault <= kRoundS3BlMax && kRoundS3BlMax <= 255, "the backlight default must not exceed the limit");

static const char* TAG = "round_s3";

/* ------------------------------------------------------------------ */
/* Display                                                             */
/* ------------------------------------------------------------------ */

static constexpr size_t kQBuf  = 14400;   /* internal DMA RAM, 20 rows of 360 px, multiple of 4 */
static constexpr int    kSlots = 16;

using round_s3::RowSpan;

static RoundS3Stats g_stats = {};
static uint32_t g_actual_khz = 0;
static bool g_te_pacing = true;

static void IRAM_ATTR dc_cb(spi_transaction_t* t) {
    const intptr_t u = (intptr_t)t->user;
    gpio_set_level((gpio_num_t)(u >> 1), (uint32_t)(u & 1));
}
static inline void* dcu(int pin, int level) { return (void*)(intptr_t)((pin << 1) | level); }

class RoundS3Display : public DisplayDriver {
public:
    void init() override {
        ESP_LOGI(TAG, "GC9B72 360x360 round: SCLK=%d MOSI=%d CS=%d DC=%d RST=%d BL=%d TE=%d",
                 kRoundS3PinSclk, kRoundS3PinMosi, kRoundS3PinCs, kRoundS3PinDc,
                 kRoundS3PinRst, kRoundS3PinBl, kRoundS3PinTe);
        quiet_led_pins();
        init_gpio();
        init_spi();
        init_backlight();
        hw_reset();
        init_sequence();
        for (int y = 0; y < kRoundS3Dia; ++y) _span[y] = round_s3::row_span(y, kRoundS3Dia);
        /* working clock */
        spi_bus_remove_device(_spi);
        _spi = nullptr;
        add_device(kRoundS3PixelHz);
        detect_te();
        set_backlight(kRoundS3BlDefault);
        ESP_LOGI(TAG, "ready: SPI %u kHz (asked %u), TE %s (period %u us), backlight %d/255",
                 (unsigned)g_actual_khz, (unsigned)(kRoundS3PixelHz / 1000),
                 g_stats.te_enabled ? "present, pacing on" : "absent",
                 (unsigned)g_stats.te_period_us, kRoundS3BlDefault);
    }

    void transfer_band(const uint16_t* band_buf, uint16_t y_start, uint16_t y_end) override {
        if (!_spi || !band_buf || !round_s3::band_valid(y_start, y_end, kRoundS3Dia)) return;

        if (round_s3::is_frame_start(y_start)) frame_start();

        /* one window as wide as the widest row of the band */
        const round_s3::Window win = round_s3::band_window(_span, y_start, y_end, kRoundS3Dia);
        const int lo = win.lo, hi = win.hi;
        if (hi <= lo) return;
        const int w = hi - lo, rows = y_end - y_start + 1;

        q_window(lo, y_start, hi - 1, y_end);

        const size_t rb = (size_t)w * 2, total = rb * rows;
        const uint8_t* base = reinterpret_cast<const uint8_t*>(band_buf);
        const size_t stride = (size_t)kRoundS3Dia * 2;
        size_t o = 0;
        while (o < total) {
            const int bi = _next_buf;
            const size_t n = round_s3::piece_len(total, o, kQBuf);
            while (_reaped < _buf_seq[bi]) q_reap_one();     /* that buffer's last send must be done */
            size_t done = 0, pos = o;
            while (done < n) {
                const round_s3::Copy c = round_s3::copy_at(pos, rb, n - done);
                memcpy(_qbuf[bi] + done, base + c.row * stride + (size_t)lo * 2 + c.col, c.len);
                done += c.len; pos += c.len;
            }
            q_pixels(_qbuf[bi], n, bi);
            _next_buf ^= 1;
            o += n;
        }

        if (round_s3::is_frame_end(y_end, kRoundS3Dia)) frame_end();
    }

    void set_backlight(uint8_t brightness) override {
        const int d = round_s3::backlight_duty(brightness, kRoundS3BlMax);
        ledc_set_duty(LEDC_LOW_SPEED_MODE, LEDC_CHANNEL_0, (uint32_t)d);
        ledc_update_duty(LEDC_LOW_SPEED_MODE, LEDC_CHANNEL_0);
    }

    void flush() { while (_reaped < _seq) q_reap_one(); }
    void set_te_pacing(bool on) { g_te_pacing = on; }

private:
    spi_device_handle_t _spi = nullptr;
    spi_transaction_t _slot[kSlots];
    uint8_t* _qbuf[2] = {nullptr, nullptr};
    uint32_t _buf_seq[2] = {0, 0};
    uint32_t _seq = 0, _reaped = 0;
    int _next_buf = 0;
    RowSpan _span[kRoundS3Dia];
    int64_t _blocked_us = 0, _frame_t0 = 0, _blocked_at_start = 0;

    /* ---- bring-up ---- */
    void quiet_led_pins() {
        for (int g : kRoundS3LedPins) {
            gpio_reset_pin((gpio_num_t)g);
            gpio_set_direction((gpio_num_t)g, GPIO_MODE_OUTPUT);
            gpio_set_level((gpio_num_t)g, 0);
        }
    }

    void init_gpio() {
        gpio_config_t o = {};
        o.mode = GPIO_MODE_OUTPUT;
        o.pin_bit_mask = (1ULL << kRoundS3PinDc) | (1ULL << kRoundS3PinRst);
        gpio_config(&o);
        gpio_set_level((gpio_num_t)kRoundS3PinRst, 1);
        gpio_config_t i = {};
        i.mode = GPIO_MODE_INPUT;
        i.pull_down_en = GPIO_PULLDOWN_ENABLE;      /* an unwired TE reads 0, not noise */
        i.pin_bit_mask = 1ULL << kRoundS3PinTe;
        gpio_config(&i);
    }

    bool add_device(uint32_t hz) {
        spi_device_interface_config_t dc = {};
        dc.clock_speed_hz = (int)hz;
        dc.mode = 0;
        dc.spics_io_num = kRoundS3PinCs;
        dc.queue_size = kSlots;
        dc.pre_cb = dc_cb;
        dc.flags = SPI_DEVICE_NO_DUMMY;
        if (spi_bus_add_device(SPI2_HOST, &dc, &_spi) != ESP_OK) { _spi = nullptr; return false; }
        int khz = 0;
        spi_device_get_actual_freq(_spi, &khz);
        g_actual_khz = (uint32_t)khz;
        return true;
    }

    void init_spi() {
        spi_bus_config_t bus = {};
        bus.mosi_io_num = kRoundS3PinMosi;
        bus.miso_io_num = -1;
        bus.sclk_io_num = kRoundS3PinSclk;
        bus.quadwp_io_num = -1;
        bus.quadhd_io_num = -1;
        bus.max_transfer_sz = (int)kQBuf;
        ESP_ERROR_CHECK(spi_bus_initialize(SPI2_HOST, &bus, SPI_DMA_CH_AUTO));
        if (!add_device(kRoundS3InitHz)) ESP_LOGE(TAG, "spi add_device failed");
        for (int i = 0; i < 2; ++i)
            _qbuf[i] = (uint8_t*)heap_caps_aligned_alloc(64, kQBuf, MALLOC_CAP_DMA | MALLOC_CAP_INTERNAL);
        if (!_qbuf[0] || !_qbuf[1]) ESP_LOGE(TAG, "bounce buffers missing: the panel will not update");
    }

    void init_backlight() {
        ledc_timer_config_t t = {};
        t.speed_mode = LEDC_LOW_SPEED_MODE;
        t.timer_num = LEDC_TIMER_0;
        t.duty_resolution = LEDC_TIMER_8_BIT;
        t.freq_hz = kRoundS3BlFreqHz;
        t.clk_cfg = LEDC_AUTO_CLK;
        ledc_timer_config(&t);
        ledc_channel_config_t c = {};
        c.speed_mode = LEDC_LOW_SPEED_MODE;
        c.channel = LEDC_CHANNEL_0;
        c.timer_sel = LEDC_TIMER_0;
        c.intr_type = LEDC_INTR_DISABLE;
        c.gpio_num = kRoundS3PinBl;
        c.duty = 0;                                 /* dark until the picture is up */
        c.hpoint = 0;
        ledc_channel_config(&c);
    }

    void hw_reset() {
        gpio_set_level((gpio_num_t)kRoundS3PinRst, 1); vTaskDelay(pdMS_TO_TICKS(10));
        gpio_set_level((gpio_num_t)kRoundS3PinRst, 0); vTaskDelay(pdMS_TO_TICKS(20));
        gpio_set_level((gpio_num_t)kRoundS3PinRst, 1); vTaskDelay(pdMS_TO_TICKS(130));
    }

    /* polling helpers: init only, queue empty */
    void p_cmd(uint8_t c) {
        spi_transaction_t t = {};
        t.user = dcu(kRoundS3PinDc, 0);
        t.flags = SPI_TRANS_USE_TXDATA;
        t.length = 8; t.tx_data[0] = c;
        spi_device_polling_transmit(_spi, &t);
    }
    void p_data(const uint8_t* p, size_t n) {
        spi_transaction_t t = {};
        t.user = dcu(kRoundS3PinDc, 1);
        if (n <= 4) { t.flags = SPI_TRANS_USE_TXDATA; memcpy(t.tx_data, p, n); } else { t.tx_buffer = p; }
        t.length = n * 8;
        spi_device_polling_transmit(_spi, &t);
    }

    /* LovyanGFX list format (round_s3_rules.h, init_step): cmd, nargs|0x80 (a delay byte follows), args..., 0xFF 0xFF ends */
    void init_sequence() {
        const uint8_t* t = round_s3_init::kGc9b72;
        const size_t len = sizeof(round_s3_init::kGc9b72);
        size_t i = 0;
        uint8_t buf[64];
        for (;;) {
            const round_s3::InitStep s = round_s3::init_step(t, len, i, sizeof buf);
            if (s.bad) { ESP_LOGE(TAG, "init table malformed"); return; }
            if (s.end) break;
            p_cmd(s.cmd);
            if (s.nargs) { memcpy(buf, t + s.args_at, s.nargs); p_data(buf, s.nargs); }
            if (s.has_delay) vTaskDelay(pdMS_TO_TICKS(s.delay_ms));
            i = s.next;
        }
        uint8_t m = kRoundS3Madctl; p_cmd(0x36); p_data(&m, 1);
        p_cmd(0x20);                                 /* inversion off */
    }

    /* ---- TE ---- */
    void detect_te() {
        g_stats.te_period_us = 0; g_stats.te_enabled = false;
        const gpio_num_t g = (gpio_num_t)kRoundS3PinTe;
        const int64_t t0 = esp_timer_get_time(), end = t0 + 300000;
        int edges = 0, last = gpio_get_level(g);
        int64_t first = 0, lastrise = 0;
        while (esp_timer_get_time() < end) {
            int v = gpio_get_level(g);
            if (v && !last) { ++edges; lastrise = esp_timer_get_time(); if (!first) first = lastrise; }
            last = v;
        }
        const uint32_t period = round_s3::te_period_us(edges, first, lastrise);
        if (period) { g_stats.te_period_us = period; g_stats.te_enabled = true; }
    }

    bool wait_te(int64_t timeout_us) {
        const gpio_num_t g = (gpio_num_t)kRoundS3PinTe;
        const int64_t t0 = esp_timer_get_time();
        while (gpio_get_level(g)) { if (esp_timer_get_time() - t0 > timeout_us) return false; }
        while (!gpio_get_level(g)) { if (esp_timer_get_time() - t0 > timeout_us) return false; }
        return true;
    }

    void frame_start() {
        flush();                                    /* previous frame fully out */
        ++g_stats.frames;
        if (g_stats.te_enabled && g_te_pacing) {
            const int64_t t = esp_timer_get_time();
            if (wait_te(kRoundS3TeTimeoutUs)) ++g_stats.te_synced; else ++g_stats.te_timeouts;
            g_stats.te_wait_us_sum += esp_timer_get_time() - t;
        }
        _frame_t0 = esp_timer_get_time();
        _blocked_at_start = _blocked_us;
    }

    void frame_end() {
        flush();
        const int64_t d = esp_timer_get_time() - _frame_t0;
        g_stats.push_us_sum += d;
        if (d > g_stats.push_us_max) g_stats.push_us_max = d;
        g_stats.blocked_us_sum += _blocked_us - _blocked_at_start;
        if (g_stats.te_period_us && d > (int64_t)g_stats.te_period_us) ++g_stats.over_period;
    }

    /* ---- queue ---- */
    void q_reap_one() {
        spi_transaction_t* r = nullptr;
        const int64_t t0 = esp_timer_get_time();
        spi_device_get_trans_result(_spi, &r, portMAX_DELAY);
        _blocked_us += esp_timer_get_time() - t0;
        ++_reaped;
    }
    spi_transaction_t* q_slot() {
        while (_seq - _reaped >= (uint32_t)kSlots) q_reap_one();
        spi_transaction_t* t = &_slot[_seq % kSlots];
        memset(t, 0, sizeof *t);
        return t;
    }
    void q_cmd(uint8_t c) {
        spi_transaction_t* t = q_slot();
        t->flags = SPI_TRANS_USE_TXDATA; t->length = 8; t->tx_data[0] = c; t->user = dcu(kRoundS3PinDc, 0);
        spi_device_queue_trans(_spi, t, portMAX_DELAY); ++_seq;
    }
    void q_data4(const uint8_t* p) {
        spi_transaction_t* t = q_slot();
        t->flags = SPI_TRANS_USE_TXDATA; t->length = 32; t->user = dcu(kRoundS3PinDc, 1);
        memcpy(t->tx_data, p, 4);
        spi_device_queue_trans(_spi, t, portMAX_DELAY); ++_seq;
    }
    void q_window(int x0, int y0, int x1, int y1) {
        const uint8_t c[4] = {(uint8_t)(x0 >> 8), (uint8_t)x0, (uint8_t)(x1 >> 8), (uint8_t)x1};
        const uint8_t r[4] = {(uint8_t)(y0 >> 8), (uint8_t)y0, (uint8_t)(y1 >> 8), (uint8_t)y1};
        q_cmd(0x2A); q_data4(c); q_cmd(0x2B); q_data4(r); q_cmd(0x2C);
    }
    void q_pixels(const uint8_t* p, size_t n, int buf) {
        spi_transaction_t* t = q_slot();
        t->tx_buffer = p; t->length = n * 8; t->user = dcu(kRoundS3PinDc, 1);
        spi_device_queue_trans(_spi, t, portMAX_DELAY); ++_seq;
        _buf_seq[buf] = _seq;
    }
};

/* ------------------------------------------------------------------ */
/* The profile                                                         */
/* ------------------------------------------------------------------ */

class RoundS3Profile : public BoardProfile {
public:
    const char* name() const override {
        return "round-s3 (ESP32-S3 SuperMini, GC9B72 360x360 round, no touch)";
    }
    PanelGeometry geometry() const override {
        return PanelGeometry{kRoundS3Dia, kRoundS3Dia, PanelShape::Round};
    }
    DisplayDriver& display() override { return _display; }
    TouchDriver* touch() override { return nullptr; }
    RoundS3Display& impl() { return _display; }

private:
    RoundS3Display _display;
};

static RoundS3Profile& profile_singleton() {
    static RoundS3Profile profile;
    return profile;
}

BoardProfile& board_profile() { return profile_singleton(); }

RoundS3Stats& round_s3_stats() { return g_stats; }
void round_s3_stats_reset() {
    const uint32_t per = g_stats.te_period_us; const bool en = g_stats.te_enabled;
    g_stats = RoundS3Stats();
    g_stats.te_period_us = per; g_stats.te_enabled = en;
}
uint32_t round_s3_actual_khz() { return g_actual_khz; }
void round_s3_set_te_pacing(bool on) { g_te_pacing = on; }
void round_s3_flush() { profile_singleton().impl().flush(); }

/* Wi-Fi driver buffers for this board, called by wifi.cpp just before the driver starts (wifi.cpp, CXC_WIFI_TUNING).  The
 * numbers are in round_s3_rules.h; the TCP window they go with is in sdkconfig.round_s3.defaults.  With PSRAM the driver and
 * lwip take their memory from it first (CONFIG_SPIRAM_TRY_ALLOCATE_WIFI_LWIP); a chip without PSRAM keeps the engine's
 * small numbers. */
extern "C" void wifi_tune_init_config(wifi_init_config_t* cfg) {
    const bool psram = heap_caps_get_total_size(MALLOC_CAP_SPIRAM) > 0;
    const round_s3::WifiBuffers b = round_s3::wifi_buffers(psram);
    cfg->static_rx_buf_num = b.static_rx;
    cfg->dynamic_rx_buf_num = b.dynamic_rx;
    cfg->dynamic_tx_buf_num = b.dynamic_tx;
    cfg->rx_ba_win = b.rx_ba_win;
    ESP_LOGI(TAG, "Wi-Fi buffers %u/%u/%u, block-ack window %u (%s)", b.static_rx, b.dynamic_rx, b.dynamic_tx, b.rx_ba_win,
             psram ? "PSRAM found" : "no PSRAM");
}
