/* fixture: the name of a driver event structure reaches a log call (a made-up handler) */
#include "esp_log.h"
static const char* TAG = "fx_link";
void fx_wifi_init(void) {
    esp_log_level_set("wifi", ESP_LOG_WARN);
    ESP_LOGI(TAG, "station started (login not logged)");
}
void fx_on_connected(const fx_event_t* e) { ESP_LOGI(TAG, "joined %s", (const char*)e->ssid); }
