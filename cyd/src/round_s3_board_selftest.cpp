/* Host test for the round-S3 board file (env native_round_s3_board): src/boards/round_s3_gc9b72.cpp is compiled whole and RUN against
 * stand-ins for the ESP-IDF calls it makes (test/round_s3_host/fake.h).  Not tested here: the chip, DMA, the clock, the real
 * driver's timing and error codes, and what the panel shows.  The test checks how many calls are made, their order after a failure
 * and the buffers, not what is sent: the DC level on a command byte, the window, the row source offset and the TE wait are not
 * shown (TE is never present here).  The stand-ins never call the transfer callback (dc_cb), so its gpio_set_level is not made or failed.
 *
 *   1. No fault: start-up reaches "ready", every band is queued and returned, no buffer or slot is reused while a transfer is pending.
 *   2. Every driver call (that one excepted), one kind at a time and each call of that kind in turn (and then that call and every later one), is made
 *      to fail, during start-up and while frames are drawn.  Required each time: no hang, no transfer queued once a start-up call
 *      that must stop the panel has failed or once a queue or result call has failed, one error line for such a failure, and the
 *      calls that only log (LED pins, TE pin, device removal, PWM set-up, backlight duty) leave the panel running.
 *   3. A failed result while a frame start waits ends the band before anything is copied or queued.
 *   4. A missing DMA buffer stops start-up: no "ready" line, nothing queued, nothing left allocated.
 *   5. A failing backlight duty call is logged once, however often the backlight is set.
 *   6. Whatever brightness is asked, 0 to 255, the duty given to the PWM never exceeds the limit of the panel header. */
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include "boards/round_s3_gc9b72.cpp"

static int fails = 0, runs = 0;
#define CHECK(c, ...) do { if (!(c)) { ++fails; printf("FAIL %s: ", #c); printf(__VA_ARGS__); puts(""); } } while (0)

enum Kind { KIND_NONE, STOP, WARN, LINK };      /* what a failed call must do: nothing, stop start-up, warn and go on, stop the queue */

/* What each failing call must do.  `pin` is the pin of a failing gpio call, `index` the number of the call of its kind. */
static Kind kind_of(int fn, int pin, int index, bool sticky) {
    auto led = [](int p) { for (int g : kRoundS3LedPins) if (g == p) return true; return false; };
    switch (fn) {
    case FN_GPIO_RESET: case FN_GPIO_DIR: return WARN;                          /* only the LED pins use these */
    case FN_GPIO_LEVEL: return led(pin) && !sticky ? WARN : STOP;               /* an LED pin; the reset line (every later call fails too if sticky) */
    case FN_GPIO_CONFIG: return index == 0 ? STOP : WARN;                       /* the output pins, then the optional TE pin */
    case FN_LEDC_TIMER: case FN_LEDC_CHANNEL: case FN_LEDC_DUTY: case FN_LEDC_UPDATE: case FN_REMOVE_DEVICE: return WARN;
    case FN_ACTUAL_FREQ: return KIND_NONE;                                      /* only the "ready" line uses the number */
    case FN_BUS_INIT: case FN_ADD_DEVICE: case FN_POLL: case FN_ALLOC: return STOP;
    default: return LINK;                                                       /* FN_QUEUE, FN_RESULT */
    }
}

static uint16_t band[kRoundS3Dia * 60];

/* What is drawn: whole frames in 16-row bands (what the engine sends), three partial repaints of rows 0..15, or whole frames in 60-row
 * bands (a band that needs three pieces, which the engine does not send but the board file accepts). */
enum Shape { FRAMES, PARTIAL, TALL };
struct Plan { Shape shape; };

static int pieces_of(int y0, int y1) {
    RowSpan span[kRoundS3Dia];
    for (int y = 0; y < kRoundS3Dia; ++y) span[y] = round_s3::row_span(y, kRoundS3Dia);
    const round_s3::Window w = round_s3::band_window(span, y0, y1, kRoundS3Dia);
    const size_t total = (size_t)(w.hi - w.lo) * 2 * (y1 - y0 + 1);
    int n = 0;
    for (size_t o = 0; o < total; o += round_s3::piece_len(total, o, kQBuf)) ++n;
    return n;
}
static int transfers_of(int y0, int y1) { return 5 + pieces_of(y0, y1); }     /* two address pairs and the write command, then the pixels */

static bool has_pattern(uint8_t p) {
    for (void* b : F.blocks) if (b) for (size_t i = 0; i < kQBuf; ++i) if (static_cast<uint8_t*>(b)[i] == p) return true;
    return false;
}

struct Outcome { int expected_all; int copied_after_fault; };

/* One run: start up, draw, set the backlight.  `fn` < 0: no fault. */
static Outcome run(int fn, int at, bool sticky, const Plan& plan, RoundS3Display& d) {
    F = Fake();
    F.fault_fn = fn; F.fault_at = at; F.sticky = sticky;
    d.init();
    Outcome o = {0, 0};
    int call = 0;
    auto draw = [&](int y0, int y1) {
        const uint8_t pattern = (uint8_t)(0x20 + call++);                 /* a different byte for every call: shows which call copied */
        memset(band, pattern, sizeof band);
        const int a0 = F.accepted, results_before = F.results, fault_before = F.fault_hit && F.accepted_at_fault >= 0;
        d.transfer_band(band, (uint16_t)y0, (uint16_t)y1);
        o.expected_all += transfers_of(y0, y1);
        /* a queue or result call failed during this call, with nothing of this call queued yet: nothing of it may be copied or queued */
        if (!fault_before && F.accepted_at_fault >= 0 && F.accepted_at_fault == a0) {
            (void)results_before;
            if (has_pattern(pattern)) ++o.copied_after_fault;
            CHECK(F.accepted == a0, "fn %d at %d: %d transfer(s) queued after the failed call that came first in this band", fn, at, F.accepted - a0);
        }
    };
    const int rows = plan.shape == TALL ? 60 : 16;
    if (plan.shape == PARTIAL) { for (int k = 0; k < 3; ++k) draw(0, 15); }
    else for (int f = 0; f < (plan.shape == TALL ? 2 : 3); ++f)
        for (int y = 0; y < kRoundS3Dia; y += rows) draw(y, y + rows - 1 < kRoundS3Dia ? y + rows - 1 : kRoundS3Dia - 1);
    d.set_backlight(10); d.set_backlight(20); d.set_backlight(30);
    return o;
}

static void check_no_fault(const Plan& plan) {
    RoundS3Display d;
    const Outcome o = run(-1, 0, false, plan, d);
    ++runs;
    const char* name = plan.shape == PARTIAL ? "partial" : plan.shape == TALL ? "tall bands" : "frames";
    CHECK(F.log_count('I', "ready") == 1, "%s: no ready line", name);
    CHECK(F.log_count('E', "") == 0 && F.log_count('W', "") == 0, "%s: a warning or error without a fault", name);
    CHECK(F.accepted == o.expected_all && F.queued == F.accepted, "%s: %d accepted, %d queued, %d expected", name, F.accepted, F.queued, o.expected_all);
    CHECK(F.results == F.accepted - (int)F.pending.size(), "%s: %d results, %d transfers, %d pending", name, F.results, F.accepted, (int)F.pending.size());
    CHECK(plan.shape == PARTIAL || F.pending.empty(), "%s: transfers still pending after the last frame", name);   /* a frame's end waits for all of it */
    CHECK(F.overwritten == 0, "%s: %d transfer(s) changed while pending (a buffer or slot reused too early)", name, F.overwritten);
    CHECK(F.alive() == 2, "%s: %d bounce buffers held", name, F.alive());
}

static void check_fault(int fn, int at, bool sticky, const Plan& plan, bool* reached) {
    RoundS3Display d;
    const Outcome o = run(fn, at, sticky, plan, d);
    ++runs;
    *reached = F.fault_hit;
    if (!F.fault_hit) return;
    const Kind kind = kind_of(fn, F.fault_pin, at, sticky);
    const char* name = fn_name(fn);
    const char* mode = sticky ? "from" : "at";
    CHECK(F.overwritten == 0, "%s %s %d: a transfer changed while pending", name, mode, at);
    CHECK(o.copied_after_fault == 0, "%s %s %d: a band was copied after a failed result at its frame start", name, mode, at);
    if (kind == STOP) {
        CHECK(F.queued == 0, "%s %s %d: %d transfer(s) queued after a failed start-up call", name, mode, at, F.queued);
        CHECK(F.log_count('I', "ready") == 0, "%s %s %d: 'ready' logged after a failed start-up call", name, mode, at);
        CHECK(F.log_count('E', "") >= 1, "%s %s %d: no error line", name, mode, at);
        if (fn == FN_ALLOC) CHECK(F.alive() == 0, "%s %s %d: %d buffer(s) left allocated", name, mode, at, F.alive());
        if (fn == FN_POLL) CHECK(F.calls[FN_POLL] == at + 1, "%s %s %d: %d polling transfers, the table went on after a failure", name, mode, at, F.calls[FN_POLL]);
    } else if (kind == WARN || kind == KIND_NONE) {
        CHECK(F.accepted == o.expected_all, "%s %s %d: the panel stopped (%d of %d transfers)", name, mode, at, F.accepted, o.expected_all);
        CHECK(F.log_count('I', "ready") == 1, "%s %s %d: no ready line", name, mode, at);
        if (kind == WARN) CHECK(F.log_count('E', "") + F.log_count('W', "") >= 1, "%s %s %d: nothing logged", name, mode, at);
    } else {
        CHECK(F.accepted == F.accepted_at_fault, "%s %s %d: %d transfer(s) queued after the failed call", name, mode, at, F.accepted - F.accepted_at_fault);
        CHECK(F.log_count('E', "") == 1, "%s %s %d: %d error lines, one expected", name, mode, at, F.log_count('E', ""));
    }
}

static void sweep(const Plan& plan) {
    for (int fn = 0; fn < FN_COUNT; ++fn)
        for (int sticky = 0; sticky < 2; ++sticky)
            for (int at = 0; at < 2000; ++at) {
                bool reached = false;
                check_fault(fn, at, sticky != 0, plan, &reached);
                if (!reached) break;
            }
}

/* A failed result while the frame start waits for the previous frame: the band is dropped before it is copied or queued. */
static void check_frame_start_failure() {
    for (int at = 0; at < 8; ++at) {
        RoundS3Display d;
        F = Fake();
        F.fault_fn = FN_RESULT; F.fault_at = at;
        d.init();
        int copied_after = 0, queued_after = 0, call = 0;
        for (int k = 0; k < 4; ++k) {
            const uint8_t pattern = (uint8_t)(0x40 + call++);
            memset(band, pattern, sizeof band);
            const bool failed_before = F.fault_hit;
            const int a0 = F.accepted;
            d.transfer_band(band, 0, 15);
            if (failed_before) { queued_after += F.accepted - a0; copied_after += has_pattern(pattern); }
        }
        ++runs;
        CHECK(queued_after == 0 && copied_after == 0, "frame-start failure at result %d: %d queued, %d copied after the failed result", at, queued_after, copied_after);
    }
}

static void check_missing_buffer(int which) {
    RoundS3Display d;
    F = Fake();
    F.fault_fn = FN_ALLOC; F.fault_at = which;
    d.init();
    memset(band, 0x55, sizeof band);
    d.transfer_band(band, 0, 15);
    d.set_backlight(50);
    ++runs;
    CHECK(F.log_count('I', "ready") == 0, "buffer %d missing: 'ready' logged", which);
    CHECK(F.queued == 0 && F.calls[FN_QUEUE] == 0, "buffer %d missing: %d transfer(s) queued", which, F.queued);
    CHECK(F.log_count('E', "bounce buffers") >= 1, "buffer %d missing: no error line naming the buffers", which);
    CHECK(F.alive() == 0, "buffer %d missing: %d left allocated", which, F.alive());
}

static void check_duty_logged_once() {
    RoundS3Display d;
    F = Fake();
    F.fault_fn = FN_LEDC_DUTY; F.fault_at = 0; F.sticky = true;
    d.init();
    for (int i = 0; i < 5; ++i) d.set_backlight((uint8_t)(10 * i));
    ++runs;
    CHECK(F.log_count(0, "backlight duty") == 1, "a failing backlight duty call is logged %d times, once expected", F.log_count(0, "backlight duty"));
    CHECK(F.log_count('I', "ready") == 1, "a failing backlight duty call stopped start-up");
}

static void check_backlight_limit() {
    RoundS3Display d;
    F = Fake();
    d.init();
    int last = -1;
    for (int b = 0; b <= 255; ++b) { d.set_backlight((uint8_t)b); last = b; }
    ++runs;
    CHECK(last == 255 && F.max_duty == kRoundS3BlMax, "the largest duty given to the PWM is %d, the limit is %d", F.max_duty, kRoundS3BlMax);
}

int main() {
    for (Shape s : {FRAMES, PARTIAL, TALL}) { check_no_fault({s}); sweep({s}); }
    check_frame_start_failure();
    check_missing_buffer(0);
    check_missing_buffer(1);
    check_duty_logged_once();
    check_backlight_limit();
    printf("round_s3 board host test: %d runs, %d failed checks\n", runs, fails);
    return fails ? 1 : 0;
}
