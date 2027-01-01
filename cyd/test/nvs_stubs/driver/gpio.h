#pragma once
/* HOST STUB for the host test of the bus binding: the escape-hatch button.  It reads pressed (the active level of the board's
 * default, low) for as many polls as nvs_sim_hatch_hold() gives, then released.  Built in only where the test is given
 * -DCXC_ESCAPE_HATCH_PIN=<n> (env native_bus_binding_nvs). */
#include <stdint.h>
#include "esp_err.h"
typedef int gpio_num_t;
enum { GPIO_MODE_INPUT = 1, GPIO_PULLUP_ENABLE = 1, GPIO_PULLUP_DISABLE = 0, GPIO_PULLDOWN_ENABLE = 1, GPIO_PULLDOWN_DISABLE = 0, GPIO_INTR_DISABLE = 0 };
typedef struct { uint64_t pin_bit_mask; int mode; int pull_up_en; int pull_down_en; int intr_type; } gpio_config_t;
int nvs_sim_hatch_poll(void);
static inline esp_err_t gpio_config(const gpio_config_t*) { return ESP_OK; }
static inline int gpio_get_level(gpio_num_t) { return nvs_sim_hatch_poll() ? 0 : 1; }
