#include "esp_log.h"
static const char* TAG = "fx_link";
void fx_wifi_init(void) {
    esp_log_level_set("wifi", ESP_LOG_WARN);
    esp_log_level_set("wifi", ESP_LOG_VERBOSE);
}
