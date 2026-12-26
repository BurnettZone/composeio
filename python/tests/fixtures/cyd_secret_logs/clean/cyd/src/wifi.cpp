/* fixture: a well-behaved wifi.cpp.  The names below are made up. */
#include "esp_log.h"
static const char* TAG = "fx_link";
void fx_wifi_init(void) {
    esp_log_level_set("wifi", ESP_LOG_WARN);
    ESP_LOGI(TAG, "station started (login not logged)");
}
static void fx_other(void) {
    ESP_LOGI(TAG, "name is %d bytes", (int)sizeof(WIFI_SSID));   /* the size, not the name */
    // ESP_LOGI(TAG, "%s", WIFI_SSID);   a comment is not a call
    const char* note = "WIFI_SSID is a made-up macro in this fixture";
    ESP_LOGI(TAG, "%s", note);
}
