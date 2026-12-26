/*
 * esp_heap_caps.h -- HOST STUB, test builds only.
 *
 * Lets the band canvas (canvas_esp32.cpp) be compiled on the host: its band buffer comes from the
 * ordinary heap.  Only the calls that file makes are here.
 */
#ifndef CXC_HOST_STUB_ESP_HEAP_CAPS_H
#define CXC_HOST_STUB_ESP_HEAP_CAPS_H

#include <cstddef>
#include <cstdlib>

#define MALLOC_CAP_DMA    1
#define MALLOC_CAP_SPIRAM 2
#define MALLOC_CAP_8BIT   4
#define MALLOC_CAP_INTERNAL 8

static inline void* heap_caps_malloc(size_t n, unsigned) { return std::malloc(n); }
static inline void heap_caps_free(void* p) { std::free(p); }

#endif /* CXC_HOST_STUB_ESP_HEAP_CAPS_H */
