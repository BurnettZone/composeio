/*
 * wifi.cpp — WiFi station mode + mDNS for CYD
 *
 * Uses ESP-IDF WiFi APIs (no Arduino).
 * Connects to the SSID/password from wifi_config.h.
 * Registers mDNS hostname "cyd" so the device is reachable as cyd.local.
 */

#include "wifi.h"
#include "wifi_retry.h"
#include "wifi_config.h"

#include <cstring>
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "esp_wifi.h"
#include "esp_netif.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "nvs_flash.h"
// mDNS removed — requires IDF component registry in ESP-IDF v5.x
// Device accessible via IP address (logged on connect)

#ifdef CXC_WIFI_TUNING
extern "C" void wifi_tune_init_config(wifi_init_config_t* cfg);   /* defined by the board profile that sets CXC_WIFI_TUNING */
#endif

/* NOT "wifi": that is the IDF driver's own tag, and wifi_init quiets it below.  This file's lines (the IP above all) must still print. */
static const char* TAG = "wifi_link";

/* Event group bits */
#define WIFI_CONNECTED_BIT  BIT0
#define WIFI_FAIL_BIT       BIT1

static EventGroupHandle_t s_wifi_event_group = nullptr;
static bool s_connected = false;
static char s_ip_str[16] = "0.0.0.0";
static WifiRetryState s_retry = {0, 0};
static constexpr int kMaxRetries = 10;
/* Fires a delayed reconnect (wifi_retry.h); null when it could not be created, then every attempt is made at once. */
static esp_timer_handle_t s_retry_timer = nullptr;

static void retry_timer_cb(void*) { esp_wifi_connect(); }

/* ------------------------------------------------------------------ */
/* Event handler                                                       */
/* ------------------------------------------------------------------ */

static void wifi_event_handler(void* arg, esp_event_base_t event_base,
                               int32_t event_id, void* event_data)
{
    if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_STA_DISCONNECTED) {
        s_connected = false;
        /* Never give up: a link that is lost, or not there at boot, must come back by itself.  The policy (wifi_retry.h, host-tested)
         * says how soon.  The FAIL bit only ends the boot-time wait.  This handler must not block, so a delayed attempt is a
         * one-shot timer, not a sleep. */
        const WifiRetryAction act = wifi_retry_on_disconnect(&s_retry, kMaxRetries);
        if (act.delay_ms > 0 && s_retry_timer) esp_timer_start_once(s_retry_timer, (uint64_t)act.delay_ms * 1000);
        else esp_wifi_connect();
        if (act.log_retry) ESP_LOGI(TAG, "Retrying connection (%d/%d)...", act.attempt, kMaxRetries);
        if (act.signal_failed) xEventGroupSetBits(s_wifi_event_group, WIFI_FAIL_BIT);
        if (act.log_giving_up) ESP_LOGE(TAG, "No connection after %d retries; still trying in the background", kMaxRetries);
    } else if (event_base == IP_EVENT && event_id == IP_EVENT_STA_GOT_IP) {
        auto* event = static_cast<ip_event_got_ip_t*>(event_data);
        snprintf(s_ip_str, sizeof(s_ip_str), IPSTR, IP2STR(&event->ip_info.ip));
        ESP_LOGI(TAG, "Connected — IP: %s", s_ip_str);
        wifi_retry_on_connected(&s_retry);
        s_connected = true;
        xEventGroupSetBits(s_wifi_event_group, WIFI_CONNECTED_BIT);
    }
}

/* mDNS removed — component not bundled in ESP-IDF v5.5.
 * Device is accessible via the IP address logged on connect.
 * To add mDNS later: `idf.py add-dependency "espressif/mdns"` */

/* ------------------------------------------------------------------ */
/* Public API                                                          */
/* ------------------------------------------------------------------ */

void wifi_init(void)
{
    /* Idempotent: config-driven boot brings WiFi up early; the capture
     * pipeline (and any later caller) must be able to call this again
     * safely. */
    static bool s_initialized = false;
    if (s_initialized) {
        if (!s_connected && s_wifi_event_group) {
            ESP_LOGI(TAG, "WiFi already initialized; waiting for reconnect...");
            xEventGroupWaitBits(s_wifi_event_group,
                                WIFI_CONNECTED_BIT, pdFALSE, pdFALSE,
                                pdMS_TO_TICKS(10000));
        }
        return;
    }
    s_initialized = true;

    /* The network name and password are credentials: keep them out of every log.  The IDF
     * driver prints the SSID at INFO ("connected with <ssid>"), so quiet its tag first.
     * That also quiets the driver's state and disconnect-reason lines; this file's own lines use TAG "wifi_link". */
    esp_log_level_set("wifi", ESP_LOG_WARN);

    /* NVS is required by the WiFi driver */
    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);

    s_wifi_event_group = xEventGroupCreate();

    esp_timer_create_args_t retry_args = {};
    retry_args.callback = &retry_timer_cb;
    retry_args.name = "wifi_retry";
    if (esp_timer_create(&retry_args, &s_retry_timer) != ESP_OK) {
        s_retry_timer = nullptr;
        ESP_LOGW(TAG, "no retry timer: reconnect attempts will follow each other without a pause");
    }

    /* Network interface */
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_create_default_wifi_sta();

    /* WiFi driver init — reduce buffer counts for CYD (no PSRAM).
     * Default: 10 static RX, 32 dynamic RX, 32 dynamic TX.
     * Reduced: 4/8/8 — saves ~40KB heap for framebuffer + rendering. */
    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    cfg.static_rx_buf_num = 4;
    cfg.dynamic_rx_buf_num = 8;
    cfg.dynamic_tx_buf_num = 8;
    cfg.rx_ba_win = 4;
    cfg.cache_tx_buf_num = 0;
#ifdef CXC_WIFI_TUNING
    /* A board that has the RAM for more throughput supplies the numbers (boards/round_s3_gc9b72.cpp); without the
     * definition nothing is called and the numbers above stand. */
    wifi_tune_init_config(&cfg);
#endif
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));
#ifdef CXC_NO_FLASH_WRITES_AFTER_PANEL
    /* the station login and the access point record stay in RAM: nothing is written to flash when it connects */
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
#endif

    /* Register event handlers */
    esp_event_handler_instance_t inst_any_id;
    esp_event_handler_instance_t inst_got_ip;
    ESP_ERROR_CHECK(esp_event_handler_instance_register(
        WIFI_EVENT, ESP_EVENT_ANY_ID, &wifi_event_handler, nullptr, &inst_any_id));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(
        IP_EVENT, IP_EVENT_STA_GOT_IP, &wifi_event_handler, nullptr, &inst_got_ip));

    /* Configure station */
    wifi_config_t wifi_config = {};
    static_assert(sizeof(WIFI_SSID) <= sizeof(wifi_config.sta.ssid), "SSID too long");
    static_assert(sizeof(WIFI_PASS) <= sizeof(wifi_config.sta.password), "Password too long");
    memcpy(wifi_config.sta.ssid, WIFI_SSID, sizeof(WIFI_SSID));
    memcpy(wifi_config.sta.password, WIFI_PASS, sizeof(WIFI_PASS));
    wifi_config.sta.threshold.authmode = WIFI_AUTH_WPA2_PSK;
#ifdef CXC_WIFI_CONNECT_STRONGEST
    /* The default is a fast scan: the first access point found with this network name is taken, which in a house with
     * several access points of one network can be a distant one.  Scan every channel and sort the results by signal: the Wi-Fi
     * driver makes the choice and joins the strongest one; nothing here picks an access point. */
    wifi_config.sta.scan_method = WIFI_ALL_CHANNEL_SCAN;
    wifi_config.sta.sort_method = WIFI_CONNECT_AP_BY_SIGNAL;
#endif

    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wifi_config));
    ESP_ERROR_CHECK(esp_wifi_start());

    ESP_LOGI(TAG, "WiFi station started — connecting (login from wifi_config.h, not logged)...");

    /* Wait for connection (up to ~10s) */
    EventBits_t bits = xEventGroupWaitBits(
        s_wifi_event_group,
        WIFI_CONNECTED_BIT | WIFI_FAIL_BIT,
        pdFALSE, pdFALSE,
        pdMS_TO_TICKS(10000));

    if (bits & WIFI_CONNECTED_BIT) {
        ESP_LOGI(TAG, "WiFi connected successfully");
    } else {
        ESP_LOGW(TAG, "WiFi connection timed out — will keep retrying in background");
    }

    /* mDNS removed — use IP address from log */
}

bool wifi_is_connected(void)
{
    return s_connected;
}

const char* wifi_get_ip(void)
{
    return s_ip_str;
}
