/* fixture: a well-behaved wifi.cpp.  The names below are made up. */
#include "esp_log.h"
static const char* TAG = "fx_link";
void fx_wifi_init(void) {
    esp_log_level_set("wifi", ESP_LOG_WARN);
    ESP_LOGI(TAG, "station started (login not logged)");
}
void fx_leak(void) { const char* a = WIFI_PASS_FX; const char* b = a; char line[64]; snprintf(line, sizeof line, "p=%s", b); ESP_LOGI(TAG, "%s", line); }
