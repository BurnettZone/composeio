/*
 * esp_err.h -- HOST STUB, test builds only.  The error type and the names the host tests use.
 */
#ifndef CXC_HOST_STUB_ESP_ERR_H
#define CXC_HOST_STUB_ESP_ERR_H

typedef int esp_err_t;
#define ESP_OK 0
#define ESP_FAIL -1

static inline const char* esp_err_to_name(esp_err_t e) { return e == ESP_OK ? "ESP_OK" : "ESP_ERR"; }

#endif /* CXC_HOST_STUB_ESP_ERR_H */
