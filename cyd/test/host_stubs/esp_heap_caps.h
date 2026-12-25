/* esp_heap_caps.h -- HOST STUB, test builds only (env native_null_unset): the heap is malloc. */
#ifndef CXC_HOST_STUB_ESP_HEAP_CAPS_H
#define CXC_HOST_STUB_ESP_HEAP_CAPS_H
#include <cstddef>
#include <cstdlib>
#define MALLOC_CAP_DMA 1
#define MALLOC_CAP_SPIRAM 2
#define MALLOC_CAP_INTERNAL 4
inline void* heap_caps_malloc(size_t n, unsigned) { return malloc(n); }
inline void heap_caps_free(void* p) { free(p); }
#endif
