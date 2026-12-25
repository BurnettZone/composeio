/* esp_timer.h -- HOST STUB, test builds only (env native_null_unset). */
#ifndef CXC_HOST_STUB_ESP_TIMER_H
#define CXC_HOST_STUB_ESP_TIMER_H
#include <cstdint>
#include <chrono>
inline int64_t esp_timer_get_time() {
    return std::chrono::duration_cast<std::chrono::microseconds>(std::chrono::steady_clock::now().time_since_epoch()).count();
}
#endif
