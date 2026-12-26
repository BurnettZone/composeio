/* fixture: the quieting call sits in code the preprocessor drops, so the driver prints the network name */
#include "esp_log.h"
static const char* TAG = "fx_link";
void fx_wifi_init(void) {
#if 0
    esp_log_level_set("wifi", ESP_LOG_WARN);
#endif
    ESP_LOGI(TAG, "station started");
}
