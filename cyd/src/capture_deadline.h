/* capture_deadline.h -- how long /capture.bmp may hold the render lock for one client.
 *
 * The capture streams the frame while the render loop is locked out.  A client on a weak or slow link takes seconds, and the
 * display stands still for all of them.  The stream gives up on a client after kCaptureGiveUpMs.
 *
 * The deadline is looked at after each row has been handed to the socket, and one hand-over can itself wait for the client (the
 * HTTP server's send timeout, 5 s by default).  So the lock is held for about 20 s at worst, not 15, and a stream whose last row
 * is the one that crosses the deadline is counted as abandoned although every row was sent. */
#ifndef CAPTURE_DEADLINE_H
#define CAPTURE_DEADLINE_H
#include <stdint.h>

static constexpr uint32_t kCaptureGiveUpMs = 15000;

/* The deadline (microseconds on the caller's clock) for a stream that starts at now_us; 0 means "no deadline". */
inline int64_t capture_deadline_from(int64_t now_us, uint32_t give_up_ms = kCaptureGiveUpMs) {
    return give_up_ms == 0 ? 0 : now_us + (int64_t)give_up_ms * 1000;
}

/* Has the stream run past its deadline?  A deadline of 0 never passes; the instant of the deadline itself is still in time. */
inline bool capture_deadline_passed(int64_t deadline_us, int64_t now_us) {
    return deadline_us > 0 && now_us > deadline_us;
}

/* What one band of the capture pass does.  On a panel drawn in bands the pass is the panel's own repaint: the canvas clears every
 * band to black, calls the draw function, and sends the band to the panel.  A band that is not drawn is a black band on the glass.
 * So the scene is drawn for every band, always; only the sending to the client stops once the stream is abandoned. */
struct CaptureBandPlan {
    bool draw;   /* run the scene's draw function for this band */
    bool send;   /* stream this band's rows to the client */
};
inline CaptureBandPlan capture_band_plan(bool stream_abandoned) {
    return CaptureBandPlan{true, !stream_abandoned};
}

#endif
