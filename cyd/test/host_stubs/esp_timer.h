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

static inline int64_t esp_timer_get_time() {
    return std::chrono::duration_cast<std::chrono::microseconds>(
               std::chrono::steady_clock::now().time_since_epoch()).count();
}

#endif /* CXC_HOST_STUB_ESP_TIMER_H */
