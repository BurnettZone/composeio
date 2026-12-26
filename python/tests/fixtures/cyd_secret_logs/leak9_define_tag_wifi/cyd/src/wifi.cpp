/* fixture: the file's own log tag is made with a macro and is named "wifi", the driver's tag that is quieted */
#include "esp_log.h"
#define TAG "wifi"
void fx_wifi_init(void) {
    esp_log_level_set("wifi", ESP_LOG_WARN);
    ESP_LOGI(TAG, "own line under the driver tag");
}
