/*
 * esp_timer.h -- HOST STUB, test builds only.  A clock the test sets by hand, in microseconds, so a test can say
 * "ten seconds later" without waiting.  Put before test/host_stubs on the include path by env native_dradis_icons.
 */
#ifndef CXC_HOST_STUB_CLOCK_ESP_TIMER_H
#define CXC_HOST_STUB_CLOCK_ESP_TIMER_H

#include <cstdint>

extern int64_t g_host_clock_us;
static inline int64_t esp_timer_get_time() { return g_host_clock_us; }

#endif /* CXC_HOST_STUB_CLOCK_ESP_TIMER_H */
