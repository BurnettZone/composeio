/*
 * esp_timer.h -- HOST STUB, test builds only.  A real steady clock, in microseconds.
 *
 * Used by the scene tests (env native_null_unset: the sprite and touch code read the clock) and by the canvas tests
 * (native_canvas_state*, native_canvas_rows*: the band canvas times its own passes, and no check reads those
 * numbers).  Each of these tests prints the same, byte for byte, with a clock that always reads zero, so none of
 * them depends on the choice.
 */
#ifndef CXC_HOST_STUB_ESP_TIMER_H
#define CXC_HOST_STUB_ESP_TIMER_H

#include <chrono>
#include <cstdint>

#include "esp_err.h"

static inline int64_t esp_timer_get_time() {
    return std::chrono::duration_cast<std::chrono::microseconds>(
               std::chrono::steady_clock::now().time_since_epoch()).count();
}

/* The one-shot timer calls (bus_binding.cpp arms a revert timer): accepted and never fired. */
typedef void* esp_timer_handle_t;
typedef enum { ESP_TIMER_TASK } esp_timer_dispatch_t;
typedef struct {
    void (*callback)(void*);
    void* arg;
    esp_timer_dispatch_t dispatch_method;
    const char* name;
    bool skip_unhandled_events;
} esp_timer_create_args_t;
static inline esp_err_t esp_timer_create(const esp_timer_create_args_t*, esp_timer_handle_t* h) { *h = (void*)1; return ESP_OK; }
static inline esp_err_t esp_timer_start_once(esp_timer_handle_t, uint64_t) { return ESP_OK; }
static inline esp_err_t esp_timer_stop(esp_timer_handle_t) { return ESP_OK; }
static inline esp_err_t esp_timer_delete(esp_timer_handle_t) { return ESP_OK; }

#endif /* CXC_HOST_STUB_ESP_TIMER_H */
