#pragma once
#include <stdint.h>
#include "FreeRTOS.h"
void nvs_sim_delay_ms(uint32_t ms);
static inline void vTaskDelay(TickType_t t) { nvs_sim_delay_ms(t); }   /* passes time for the escape hatch's measure only; no timer fires */
