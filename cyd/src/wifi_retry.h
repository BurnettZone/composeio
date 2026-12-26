/*
 * wifi_retry.h -- the reconnect policy of wifi.cpp as a pure function, so it is tested on the host (env native_wifi_retry).
 *
 * A station that loses its link, or never had one, must come back by itself however late: every disconnect asks for another
 * connect attempt and the board never gives up.  What changes with time is only how soon:
 *   - the first `max_logged` disconnects reconnect at once and are logged (the quick tries of a boot or a short dropout);
 *   - the next one raises the "boot wait failed" signal, exactly once, and logs once that the board keeps trying in the
 *     background;
 *   - from then on each attempt waits first: 5 s, then 10 s, 20 s, and 30 s for every later one.  Each attempt is a scan of the
 *     channels and a join, so with no access point in reach an immediate retry would keep the radio busy for ever.  At 30 s a
 *     board that was cut off for hours is back within half a minute of the access point returning.
 * A connection resets the count: the next outage starts again with quick tries.
 */
#ifndef WIFI_RETRY_H
#define WIFI_RETRY_H
#include <stdint.h>

static constexpr uint32_t kWifiRetryFirstDelayMs = 5000;
static constexpr uint32_t kWifiRetryMaxDelayMs = 30000;

struct WifiRetryState {
    int count;   /* disconnects since the last connection, stops at max_logged + 1 */
    int late;    /* delayed attempts since then */
};

struct WifiRetryAction {
    bool reconnect;        /* always true: there is no giving up */
    uint32_t delay_ms;     /* wait this long before the attempt; 0 = at once */
    bool log_retry;        /* print "Retrying (n/max)" */
    bool signal_failed;    /* set the boot-wait FAIL bit (once) */
    bool log_giving_up;    /* print the one-time "still retrying" line */
    int  attempt;          /* n for the log line */
};

static inline uint32_t wifi_retry_late_delay_ms(int late) {
    uint32_t d = kWifiRetryFirstDelayMs;
    for (int i = 0; i < late && d < kWifiRetryMaxDelayMs; ++i) d *= 2;
    return d < kWifiRetryMaxDelayMs ? d : kWifiRetryMaxDelayMs;
}

static inline WifiRetryAction wifi_retry_on_disconnect(WifiRetryState* s, int max_logged) {
    WifiRetryAction a = {true, 0, false, false, false, 0};
    if (s->count < max_logged) {
        s->count++;
        a.log_retry = true;
        a.attempt = s->count;
        return a;
    }
    if (s->count == max_logged) {
        s->count++;
        a.signal_failed = true;
        a.log_giving_up = true;
    }
    a.delay_ms = wifi_retry_late_delay_ms(s->late);
    s->late++;
    return a;
}

/* Association succeeded: the next outage starts a fresh count. */
static inline void wifi_retry_on_connected(WifiRetryState* s) { s->count = 0; s->late = 0; }

#endif
