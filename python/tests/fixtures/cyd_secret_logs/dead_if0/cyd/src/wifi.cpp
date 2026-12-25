/* fixture: a leak inside "#if 0" is not code; the "#else" branch of an "#if 0" is code (here it quiets the driver tag) */
#include "esp_log.h"
static const char* TAG = "fx_link";
void fx_wifi_init(void) {
#if 0
    ESP_LOGI(TAG, "%s", WIFI_SSID);
    esp_log_level_set("wifi", ESP_LOG_VERBOSE);
#else
    esp_log_level_set("wifi", ESP_LOG_WARN);
#endif
    ESP_LOGI(TAG, "station started (login not logged)");
}
