/* fixture: the name in a scan record reaches a log call */
#include "esp_log.h"
static const char* TAG = "fx_link";
void fx_wifi_init(void) {
    esp_log_level_set("wifi", ESP_LOG_WARN);
    ESP_LOGI(TAG, "station started (login not logged)");
}
void fx_scan(fx_record_t ap) { ESP_LOGI(TAG, "seen %s", (char*)ap.ssid); }
