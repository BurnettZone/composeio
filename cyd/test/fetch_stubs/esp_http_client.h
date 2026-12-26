/* Host stand-in for the part of ESP-IDF's esp_http_client.h that cyd/src/config_fetch.cpp uses (see config_fetch_selftest.cpp). */
#pragma once
#include <cstddef>
#include <cstdint>
typedef int esp_err_t;
#ifndef ESP_OK
#define ESP_OK 0
#define ESP_FAIL -1
#endif
enum { HTTP_METHOD_GET = 0 };
struct esp_http_client_config_t { const char* url; int method; int timeout_ms; };
typedef struct fake_client* esp_http_client_handle_t;
esp_http_client_handle_t esp_http_client_init(const esp_http_client_config_t*);
esp_err_t esp_http_client_open(esp_http_client_handle_t, int);
int64_t esp_http_client_fetch_headers(esp_http_client_handle_t);
int esp_http_client_get_status_code(esp_http_client_handle_t);
esp_err_t esp_http_client_get_header(esp_http_client_handle_t, const char*, char**);
int esp_http_client_read(esp_http_client_handle_t, char*, int);
esp_err_t esp_http_client_close(esp_http_client_handle_t);
esp_err_t esp_http_client_cleanup(esp_http_client_handle_t);
