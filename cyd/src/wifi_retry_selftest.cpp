/* Host test for the reconnect policy (env native_wifi_retry). */
#include "wifi_retry.h"
#include <cstdio>
#include <cstdint>
static int fails = 0;
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++fails; } } while (0)
int main() {
    WifiRetryState s = {0, 0};
    int logged = 0, failed = 0, gaveup = 0;
    uint64_t wait_ms = 0;
    for (int i = 0; i < 100000; ++i) {                      /* no access point answers for a very long time */
        WifiRetryAction a = wifi_retry_on_disconnect(&s, 10);
        CHECK(a.reconnect);                                 /* never gives up */
        logged += a.log_retry; failed += a.signal_failed; gaveup += a.log_giving_up;
        wait_ms += a.delay_ms;
        if (i < 10) CHECK(a.log_retry && a.attempt == i + 1 && !a.signal_failed && a.delay_ms == 0);   /* quick tries */
        if (i == 10) CHECK(a.signal_failed && a.log_giving_up && a.delay_ms == 5000);
        if (i == 11) CHECK(!a.signal_failed && !a.log_retry && a.delay_ms == 10000);
        if (i == 12) CHECK(a.delay_ms == 20000);
        if (i >= 13) CHECK(a.delay_ms == 30000);            /* and then every 30 s, never longer, never shorter */
        if (i >= 10) CHECK(a.delay_ms >= 5000 && a.delay_ms <= 30000);
    }
    CHECK(logged == 10);
    CHECK(failed == 1);                                     /* FAIL bit exactly once */
    CHECK(gaveup == 1);
    /* hours without an access point: 3 h = 10800 s gives about 360 attempts, not a tight loop */
    {
        WifiRetryState h = {0, 0};
        uint64_t t = 0; int attempts = 0;
        while (t < 10800000ull && attempts < 100000) { WifiRetryAction a = wifi_retry_on_disconnect(&h, 10); t += a.delay_ms; ++attempts; }
        CHECK(attempts > 340 && attempts < 380);
    }
    (void)wait_ms;
    wifi_retry_on_connected(&s);
    CHECK(s.count == 0 && s.late == 0);
    WifiRetryAction b = wifi_retry_on_disconnect(&s, 10);
    CHECK(b.reconnect && b.log_retry && b.attempt == 1 && b.delay_ms == 0);   /* the next outage starts with quick tries */
    printf(fails ? "wifi_retry: %d FAILED\n" : "wifi_retry: all pass\n", fails);
    return fails ? 1 : 0;
}
