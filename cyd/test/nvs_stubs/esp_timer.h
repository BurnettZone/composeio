#pragma once
/* HOST STUB for the host test of the bus binding (env native_bus_binding_nvs): the one-shot timer calls bus_binding.cpp
 * makes.  A timer here never fires by itself; the test fires it with nvs_sim_timer_fire() and reads what the code did
 * to it (armed, for how long, how many times started or stopped).  Not the real esp_timer: no task, no clock. */
#include <stdint.h>
#include "esp_err.h"

struct SimTimer;
typedef SimTimer* esp_timer_handle_t;
typedef enum { ESP_TIMER_TASK } esp_timer_dispatch_t;
typedef struct {
    void (*callback)(void*);
    void* arg;
    esp_timer_dispatch_t dispatch_method;
    const char* name;
    bool skip_unhandled_events;
} esp_timer_create_args_t;

int64_t nvs_sim_time_us(void);
static inline int64_t esp_timer_get_time() { return nvs_sim_time_us(); }
esp_err_t esp_timer_create(const esp_timer_create_args_t* args, esp_timer_handle_t* h);
esp_err_t esp_timer_start_once(esp_timer_handle_t h, uint64_t delay_us);
esp_err_t esp_timer_stop(esp_timer_handle_t h);
esp_err_t esp_timer_delete(esp_timer_handle_t h);
