#include "esp_log.h"
static const char* TAG = "wifi";
void fx_wifi_init(void) {
    esp_log_level_set("wifi", ESP_LOG_WARN);
    ESP_LOGI(TAG, "own line under the driver tag");
}
