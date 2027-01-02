/* Host test (env native_capture_deadline): the give-up time of a /capture.bmp stream. */
#include "capture_deadline.h"
#include <cstdio>
#include <cstdint>
static int fails = 0;
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++fails; } } while (0)
int main() {
    const int64_t t0 = 5000000;                                   /* 5 s after boot */
    const int64_t d = capture_deadline_from(t0);
    CHECK(d == t0 + 15000000);                                    /* 15 s */
    CHECK(!capture_deadline_passed(d, t0));
    CHECK(!capture_deadline_passed(d, t0 + 14999999));
    CHECK(!capture_deadline_passed(d, d));                        /* the instant itself is in time */
    CHECK(capture_deadline_passed(d, d + 1));
    CHECK(capture_deadline_passed(d, t0 + 60000000));
    CHECK(capture_deadline_from(t0, 0) == 0);                     /* 0 ms: no deadline */
    CHECK(!capture_deadline_passed(0, t0 + 600000000));           /* a deadline of 0 never passes */
    CHECK(capture_deadline_from(0, 1) == 1000);
    CHECK(capture_band_plan(false).draw && capture_band_plan(false).send);     /* a live stream: draw and send */
    CHECK(capture_band_plan(true).draw && !capture_band_plan(true).send);      /* an abandoned one: still draw (no black band), send nothing */
    printf(fails ? "capture_deadline: %d FAILED\n" : "capture_deadline: all pass\n", fails);
    return fails ? 1 : 0;
}
