#pragma once
#include <cstdint>
#define ESP_MAC_WIFI_STA 0
inline int esp_read_mac(uint8_t* m, int) { m[3] = 0xab; m[4] = 0xcd; m[5] = 0xef; return 0; }
