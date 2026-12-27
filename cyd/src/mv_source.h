/*
 * mv_source.h -- a source of pictures for the camera display: what runs behind MvIntake (mv_core.h).
 *
 * Two sources are meant to exist and never run together; the widget runs the one that the description names and
 * starts the other when the description's kind changes:
 *   http-mjpeg  an MJPEG stream over HTTP, cut into pictures by mv_split.h;
 *   bus         the media lane of spec 108: frames in MQTT messages, read head first by mv_frame.h.
 * This file holds what both share, and the bus one (MvLaneSource) over a transport the caller supplies.
 *
 * NOT here: the lane's transport on the chip (a second MQTT client with its own socket, as the spec requires) and the
 * demand record (IF-MEDIA-DEMAND, which the board must publish, refreshed every 5 s, or a producer sends nothing).  Only a
 * fake transport in the host test stands behind MvLaneTransport.  MQTT 3.1.1, which the board's control connection speaks,
 * cannot expire a retained demand record; that needs its own answer before the lane can run on a board.
 *
 * No ESP-IDF, no allocation, no thread of its own: the caller owns the task and run() returns when stop() is called.
 *
 * Which task may call what (MvLaneSource):
 *   source task (the one that calls run(); the transport's pump and on_data run inside it, on the same task):
 *                run, attach, on_data, end_of_connection, tick
 *   any task   : stop (an atomic flag), stats, frames, snapshot
 * The counters are written only by the source task, in working copies that no other task reads.  At the end of every call
 * that changes them, the source task copies them whole, under the lock the caller gave (MvLockOps), into a published copy;
 * stats(), frames() and snapshot() return that copy, taken under the same lock, so another task never sees a counter torn
 * or two counters of different moments.  The published copy is up to date as of the end of the source task's last call.
 * LIMIT: with no lock given (the default, for a caller that has one task) the same copy is made and read without it, and
 * a second task may then read a count torn on a 32 bit chip; give a lock when another task reads the counters.
 */
#ifndef MV_SOURCE_H
#define MV_SOURCE_H

#include "mv_core.h"
#include "mv_frame.h"

/* What a source needs of the platform: the clock, the link, a sleep taken in slices, and the task's heartbeat for the
 * watchdog (called at every pass of every loop and every bounded wait: "this task is going round", never "a picture came"). */
struct MvSourceHost {
    uint32_t (*now_ms)(void* user);
    bool (*link_up)(void* user);
    void (*sleep_ms)(void* user, uint32_t ms);   /* called in slices of at most 50 ms */
    void (*beat)(void* user) = nullptr;
    void* user;
};

struct MvSourceStats {
    uint32_t connects = 0;        /* a connection that was opened */
    uint32_t connect_fail = 0;    /* one that could not be opened */
    uint32_t ended = 0;           /* a connection that ended by itself */
    uint32_t switches = 0;        /* a connection closed because the description or the link changed */
    uint32_t stalls = 0;          /* no frame for no_signal_after_ms: the order memory was reset */
    uint32_t out_of_place = 0;    /* fragments that did not belong to the message in progress */
    uint32_t last_delay_ms = 0;   /* the last wait before a retry (never above 5000) */
};

class MvSource {
public:
    virtual ~MvSource() = default;
    virtual void run() = 0;                      /* until stop() */
    virtual void stop() = 0;
    virtual MvSourceStats stats() const = 0;
};

class MvLaneSource;

/* A connection to the lane's broker, subscribed to _media/<lane>/<variant>.  The chip's own transport is a later change. */
class MvLaneTransport {
public:
    virtual ~MvLaneTransport() = default;
    virtual bool open(const char* lane, const char* variant) = 0;
    /* Wait up to wait_ms and hand over what arrived by calling sink.on_data(chunk, len, offset, total) for each fragment of
     * a message, in order, offset 0 first.  false: the connection ended. */
    virtual bool pump(MvLaneSource& sink, uint32_t wait_ms) = 0;
    virtual void close() = 0;
};

class MvLaneSource : public MvSource {
public:
    static constexpr uint32_t kNoSignalAfterMs = 2000;   /* a silence this long is a stall: the next frame is always newer */

    MvLaneSource(MvDescKeeper* keeper, MvIntake* intake, MvLaneTransport* transport, const MvSourceHost& host,
                 uint32_t no_signal_after_ms = kNoSignalAfterMs, const MvLockOps* lock = nullptr);

    /* The task: while the description is a running bus stream and the link is up, keep a connection to its lane and
     * variant; reconnect at most 5 s apart; close it at once when the description or the link changes. */
    void run() override;
    void stop() override { _stop.store(true); }          /* any task */
    MvSourceStats stats() const override;                /* any task: a whole copy, as of the source task's last call */
    MvFrameCounters frames() const;                      /* any task: a whole copy, as of the source task's last call */
    void snapshot(MvSourceStats& s, MvFrameCounters& f) const;   /* any task: both, of the same moment */

    /* Called by the transport: one fragment of a message of `total` bytes, `offset` bytes in.  The message is read head
     * first (rules 1 to 3 of the frame header against its total length), then the codec bytes are written straight into a
     * buffer from MvIntake::begin(): no second copy.  A message that is cut, or a fragment out of place, aborts the
     * picture and counts a malformed frame. */
    void on_data(const uint8_t* chunk, size_t len, size_t offset, size_t total);
    /* The connection ended: a message in progress is abandoned, and the next frame is always newer. */
    void end_of_connection();
    /* Called from time to time: after no_signal_after_ms without an accepted frame the order memory is reset (once). */
    void tick(uint32_t now);
    /* Start reading the stream the descriptor names: the frame limit is its max_frame_bytes (and the buffers'). */
    void attach(const MvDescriptor& d, uint32_t now);

private:
    enum class State : uint8_t { Idle, Head, SkipHeader, Body, Drain };

    void begin_message(size_t total);
    void feed(const uint8_t* p, size_t n);
    void finish_frame();
    void abandon();
    bool wait(uint32_t ms, uint32_t gen);
    void beat() { if (_h.beat) _h.beat(_h.user); }
    void publish();                                      /* source task: copy the working counters, whole, under the lock */

    MvDescKeeper* _keeper;
    MvIntake* _in;
    MvLaneTransport* _t;
    MvSourceHost _h;
    uint32_t _after;
    MvFrameReceiver _rx{0};
    MvBackoff _backoff;
    std::atomic<bool> _stop{false};
    const MvLockOps* _lock;
    MvSourceStats _s;                                    /* working copy: the source task only */
    MvSourceStats _pub_s;                                /* published copy: under _lock */
    MvFrameCounters _pub_f;                              /* published copy: under _lock */

    State _st = State::Idle;
    size_t _total = 0, _got = 0;
    uint8_t _hdr[kMvFrameHeaderMin];
    size_t _hdr_have = 0;
    MvFrameHeader _fh;
    size_t _off = 0, _skip_left = 0;
    uint8_t* _buf = nullptr;
    size_t _codec_len = 0, _written = 0;
    uint32_t _last_accept = 0;
    bool _stalled = false;
    bool _frame_since_connect = false;
};

#endif /* MV_SOURCE_H */
