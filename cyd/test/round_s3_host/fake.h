/* HOST STAND-INS for the ESP-IDF calls that src/boards/round_s3_gc9b72.cpp makes, for env native_round_s3_board only.
 *
 * Every call is counted, and one call can be told to fail (or every call of one kind from the n-th on).  The SPI queue is
 * modelled: a transfer queued stays pending until its result is fetched, its bytes are copied when it is queued, and a transfer
 * whose buffer or slot changed while it was pending is counted (a bounce buffer reused too early).  A wait for a result when
 * nothing is pending ends the program at once ("HANG"); so does a run of more than a million driver calls ("SPIN").
 * The stand-ins know nothing of the real driver's timing, DMA, clock or pins: they hold the logic of the board file, not the chip. */
#pragma once
#include <cstddef>
#include <cstdint>
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <string>
#include <utility>
#include <vector>

typedef int esp_err_t;
enum { ESP_OK = 0, ESP_FAIL = -1 };
inline const char* esp_err_to_name(esp_err_t) { return "ERR"; }
#define IRAM_ATTR
#define portMAX_DELAY 0xffffffffu
#define pdMS_TO_TICKS(x) (x)
inline void vTaskDelay(int) {}

enum Fn { FN_GPIO_RESET, FN_GPIO_DIR, FN_GPIO_LEVEL, FN_GPIO_CONFIG, FN_LEDC_TIMER, FN_LEDC_CHANNEL, FN_LEDC_DUTY, FN_LEDC_UPDATE,
          FN_BUS_INIT, FN_ADD_DEVICE, FN_REMOVE_DEVICE, FN_ACTUAL_FREQ, FN_POLL, FN_QUEUE, FN_RESULT, FN_ALLOC, FN_COUNT };
inline const char* fn_name(int f) {
    static const char* n[] = {"gpio_reset_pin", "gpio_set_direction", "gpio_set_level", "gpio_config", "ledc_timer_config",
                              "ledc_channel_config", "ledc_set_duty", "ledc_update_duty", "spi_bus_initialize", "spi_bus_add_device",
                              "spi_bus_remove_device", "spi_device_get_actual_freq", "spi_device_polling_transmit",
                              "spi_device_queue_trans", "spi_device_get_trans_result", "heap_caps_aligned_alloc"};
    return n[f];
}

struct spi_transaction_t { uint32_t flags; size_t length; void* user; const void* tx_buffer; uint8_t tx_data[4]; };

struct Pending { spi_transaction_t* t; spi_transaction_t seen; std::vector<uint8_t> bytes; };

struct Fake {
    int fault_fn = -1, fault_at = 0;          /* which kind of call fails, from which call of that kind (counted from 0) */
    bool sticky = false;                      /* false: only that one call fails; true: it and every later call of that kind */
    int calls[FN_COUNT] = {};
    bool fault_hit = false;                   /* the failing call was reached */
    int fault_pin = -1;                       /* the pin argument of the first failing gpio call */
    int accepted_at_fault = -1;               /* transfers accepted when a queue or result call first failed */
    int total_calls = 0, queued = 0, accepted = 0, results = 0, overwritten = 0, max_duty = -1;   /* max_duty: the largest duty asked of the PWM */
    std::deque<Pending> pending;
    std::vector<std::pair<char, std::string>> log;
    std::vector<void*> blocks;                /* every block handed out, nullptr once freed */
    bool hit(Fn f, int pin = -1) {
        if (++total_calls > 1000000) { puts("SPIN: more than a million driver calls"); exit(3); }
        const int k = calls[f]++;
        if (fault_fn != (int)f) return false;
        const bool h = sticky ? k >= fault_at : k == fault_at;
        if (h && !fault_hit) { fault_hit = true; fault_pin = pin; }
        if (h && (f == FN_QUEUE || f == FN_RESULT) && accepted_at_fault < 0) accepted_at_fault = accepted;
        return h;
    }
    int log_count(char level, const char* text) const {
        int n = 0;
        for (const auto& l : log) if ((level == 0 || l.first == level) && l.second.find(text) != std::string::npos) ++n;
        return n;
    }
    int alive() const { int n = 0; for (void* p : blocks) n += p != nullptr; return n; }
};
inline Fake F;

inline void fake_log(char level, const char* fmt, ...) {
    char text[256];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(text, sizeof text, fmt, ap);
    va_end(ap);
    F.log.emplace_back(level, text);
}
#define ESP_LOGI(tag, ...) fake_log('I', __VA_ARGS__)
#define ESP_LOGW(tag, ...) fake_log('W', __VA_ARGS__)
#define ESP_LOGE(tag, ...) fake_log('E', __VA_ARGS__)

/* ---- pins ---- */
typedef int gpio_num_t;
enum { GPIO_MODE_OUTPUT, GPIO_MODE_INPUT, GPIO_PULLDOWN_ENABLE = 1 };
struct gpio_config_t { int mode, pull_down_en; uint64_t pin_bit_mask; };
inline esp_err_t gpio_reset_pin(gpio_num_t p) { return F.hit(FN_GPIO_RESET, p) ? ESP_FAIL : ESP_OK; }
inline esp_err_t gpio_set_direction(gpio_num_t p, int) { return F.hit(FN_GPIO_DIR, p) ? ESP_FAIL : ESP_OK; }
inline esp_err_t gpio_set_level(gpio_num_t p, uint32_t) { return F.hit(FN_GPIO_LEVEL, p) ? ESP_FAIL : ESP_OK; }
inline esp_err_t gpio_config(const gpio_config_t*) { return F.hit(FN_GPIO_CONFIG) ? ESP_FAIL : ESP_OK; }
inline int gpio_get_level(gpio_num_t) { return 0; }      /* no TE signal */

/* ---- backlight ---- */
enum { LEDC_LOW_SPEED_MODE, LEDC_TIMER_0 = 0, LEDC_CHANNEL_0 = 0, LEDC_TIMER_8_BIT = 8, LEDC_AUTO_CLK = 0, LEDC_INTR_DISABLE = 0 };
struct ledc_timer_config_t { int speed_mode, timer_num, duty_resolution, freq_hz, clk_cfg; };
struct ledc_channel_config_t { int speed_mode, channel, timer_sel, intr_type, gpio_num, duty, hpoint; };
inline esp_err_t ledc_timer_config(const ledc_timer_config_t*) { return F.hit(FN_LEDC_TIMER) ? ESP_FAIL : ESP_OK; }
inline esp_err_t ledc_channel_config(const ledc_channel_config_t*) { return F.hit(FN_LEDC_CHANNEL) ? ESP_FAIL : ESP_OK; }
inline esp_err_t ledc_set_duty(int, int, uint32_t d) { if ((int)d > F.max_duty) F.max_duty = (int)d; return F.hit(FN_LEDC_DUTY) ? ESP_FAIL : ESP_OK; }
inline esp_err_t ledc_update_duty(int, int) { return F.hit(FN_LEDC_UPDATE) ? ESP_FAIL : ESP_OK; }

/* ---- SPI ---- */
enum { SPI2_HOST = 1, SPI_DMA_CH_AUTO = 3, SPI_TRANS_USE_TXDATA = 1, SPI_DEVICE_NO_DUMMY = 1 };
typedef void* spi_device_handle_t;
struct spi_device_interface_config_t { int clock_speed_hz, mode, spics_io_num, queue_size; void (*pre_cb)(spi_transaction_t*); int flags; };
struct spi_bus_config_t { int mosi_io_num, miso_io_num, sclk_io_num, quadwp_io_num, quadhd_io_num, max_transfer_sz; };
inline esp_err_t spi_bus_initialize(int, const spi_bus_config_t*, int) { return F.hit(FN_BUS_INIT) ? ESP_FAIL : ESP_OK; }
inline esp_err_t spi_bus_add_device(int, const spi_device_interface_config_t*, spi_device_handle_t* h) {
    if (F.hit(FN_ADD_DEVICE)) return ESP_FAIL;
    *h = (void*)1;
    return ESP_OK;
}
inline esp_err_t spi_bus_remove_device(spi_device_handle_t) { return F.hit(FN_REMOVE_DEVICE) ? ESP_FAIL : ESP_OK; }
inline esp_err_t spi_device_get_actual_freq(spi_device_handle_t, int* khz) { *khz = 80000; return F.hit(FN_ACTUAL_FREQ) ? ESP_FAIL : ESP_OK; }
inline esp_err_t spi_device_polling_transmit(spi_device_handle_t, spi_transaction_t*) { return F.hit(FN_POLL) ? ESP_FAIL : ESP_OK; }

inline std::vector<uint8_t> fake_bytes(const spi_transaction_t* t) {
    if (t->flags & SPI_TRANS_USE_TXDATA) return std::vector<uint8_t>(t->tx_data, t->tx_data + 4);
    const uint8_t* p = static_cast<const uint8_t*>(t->tx_buffer);
    return std::vector<uint8_t>(p, p + t->length / 8);
}
inline esp_err_t spi_device_queue_trans(spi_device_handle_t, spi_transaction_t* t, uint32_t) {
    ++F.queued;
    if (F.hit(FN_QUEUE)) return ESP_FAIL;
    F.pending.push_back({t, *t, fake_bytes(t)});
    ++F.accepted;
    return ESP_OK;
}
inline esp_err_t spi_device_get_trans_result(spi_device_handle_t, spi_transaction_t** out, uint32_t) {
    if (F.hit(FN_RESULT)) return ESP_FAIL;
    if (F.pending.empty()) { puts("HANG: waiting for a result that can never come"); exit(3); }
    const Pending p = F.pending.front();
    F.pending.pop_front();
    if (memcmp(p.t, &p.seen, sizeof p.seen) != 0 || fake_bytes(p.t) != p.bytes) ++F.overwritten;   /* changed while queued */
    ++F.results;
    *out = p.t;
    return ESP_OK;
}

/* ---- memory, time, Wi-Fi ---- */
enum { MALLOC_CAP_DMA = 1, MALLOC_CAP_INTERNAL = 2, MALLOC_CAP_SPIRAM = 4 };
inline void* heap_caps_aligned_alloc(size_t a, size_t n, int) {
    if (F.hit(FN_ALLOC)) return nullptr;
    void* p = nullptr;
    if (posix_memalign(&p, a, n) != 0) return nullptr;
    memset(p, 0xEE, n);
    F.blocks.push_back(p);
    return p;
}
inline void heap_caps_free(void* p) {
    if (!p) return;
    for (void*& b : F.blocks) if (b == p) b = nullptr;
    free(p);
}
inline size_t heap_caps_get_total_size(int) { return 0; }
inline int64_t esp_timer_get_time() { static int64_t t; return t += 50000; }
struct wifi_init_config_t { int static_rx_buf_num, dynamic_rx_buf_num, dynamic_tx_buf_num, rx_ba_win; };
