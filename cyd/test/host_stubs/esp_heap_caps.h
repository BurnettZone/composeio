/*
 * esp_heap_caps.h -- HOST STUB, test builds only.
 *
 * Lets the band canvas (canvas_esp32.cpp), the frame buffer canvas (canvas_qualia.cpp) and the scene tests that
 * link the band canvas (env native_null_unset) be compiled on the host: every allocation comes from the ordinary
 * heap.  Only the calls and capability flags those files use are here.  The flag values are the ones of the
 * ESP-IDF header (components/heap/include/esp_heap_caps.h), so no two differ and none is zero.
 */
#ifndef CXC_HOST_STUB_ESP_HEAP_CAPS_H
#define CXC_HOST_STUB_ESP_HEAP_CAPS_H

#include <cstddef>
#include <cstdlib>

#define MALLOC_CAP_8BIT     (1 << 2)
#define MALLOC_CAP_DMA      (1 << 3)
#define MALLOC_CAP_SPIRAM   (1 << 10)
#define MALLOC_CAP_INTERNAL (1 << 11)

static inline void* heap_caps_malloc(size_t n, unsigned) { return std::malloc(n); }
static inline void heap_caps_free(void* p) { std::free(p); }

#endif /* CXC_HOST_STUB_ESP_HEAP_CAPS_H */
