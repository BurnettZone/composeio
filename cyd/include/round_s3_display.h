/*
 * round_s3_display.h -- counters the round-S3 board profile keeps about its
 * own pushes, for bring-up and measurement programs.  The firmware itself
 * never reads them.  Defined in boards/round_s3_gc9b72.cpp.
 */
#ifndef ROUND_S3_DISPLAY_H
#define ROUND_S3_DISPLAY_H

#include <cstdint>

struct RoundS3Stats {
    uint32_t frames;          /* frame starts (a transfer_band with y_start == 0) */
    uint32_t te_synced;       /* frame starts that waited for and saw a TE edge */
    uint32_t te_timeouts;     /* frame starts where no TE edge came in time */
    uint32_t over_period;     /* frames whose push took longer than one TE period */
    int64_t  push_us_sum;     /* sum of frame push times, first band queued .. last byte out */
    int64_t  push_us_max;
    int64_t  blocked_us_sum;  /* time the task slept waiting for the SPI queue */
    int64_t  te_wait_us_sum;
    uint32_t te_period_us;    /* measured once at start; 0 = no TE line seen */
    bool     te_enabled;      /* pacing on (a TE line was seen at init) */
};

RoundS3Stats& round_s3_stats();
void round_s3_stats_reset();
/* The clock the SPI driver reports, in kHz. */
uint32_t round_s3_actual_khz();
/* Pacing can be switched off to measure the cost of not pacing. */
void round_s3_set_te_pacing(bool on);
/* Wait until every queued transfer has left the chip (end of a frame). */
void round_s3_flush();

#endif /* ROUND_S3_DISPLAY_H */
