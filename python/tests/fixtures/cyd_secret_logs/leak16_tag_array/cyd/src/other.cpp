#include "esp_log.h"
/* fixture: the driver tag as an array */
static const char TAG[] = "wifi";
void fx_other(void) { ESP_LOGI(TAG, "hello"); }
