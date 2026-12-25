#include "esp_log.h"
/* fixture: shapes that look like the leaks and are not */
static const char TAG[] = "fx_link";
void fx_ok(Print* out, FILE* f) {
    esp_log_level_set("*", ESP_LOG_WARN);
    out->println("hello");
    out->printf("%d", 3);
    fwrite("x", 1, 1, f);
}
