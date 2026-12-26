/* fixture: a well-behaved wifi.cpp.  The names below are made up. */
#include "esp_log.h"
static const char* TAG = "fx_link";
void fx_wifi_init(void) {
    esp_log_level_set("wifi", ESP_LOG_WARN);
    ESP_LOGI(TAG, "station started (login not logged)");
}
void fx_leak(void) { char buf[33]; strncpy(buf, WIFI_SSID, 32); ESP_LOGI(TAG, "%s", buf); }
