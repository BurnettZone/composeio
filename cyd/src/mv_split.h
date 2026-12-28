/*
 * mv_split.h -- multipart/x-mixed-replace splitter for the media_view widget.
 *
 * The HTTP source of the camera picture logic (spec 108, transport http-mjpeg).
 *
 * Splits a byte stream of parts
 *
 *     --boundary CRLF
 *     Content-Type: image/jpeg CRLF
 *     Content-Length: N CRLF
 *     [X-Sequence: n CRLF] [X-Capture-Time: t CRLF]
 *     CRLF
 *     <N bytes> CRLF
 *
 * by Content-Length, never by searching the body for the boundary.  The bytes
 * arrive in chunks of any size (1 byte to the whole stream); the result must
 * be the same.  The body goes straight into a buffer the sink hands out, so
 * the splitter itself holds only a 256 byte header line and a few counters.
 *
 * What it refuses, and counts (never publishes):
 *   oversize  a part longer than the buffer the sink offers (skipped by length)
 *   broken    a body that does not start FF D8 or end FF D9 (a wrong
 *             Content-Length, a cut picture, a text body)
 *   header    a part without a usable Content-Length (not plain digits, or given twice with
 *             two values), a header line over 255 bytes, a length of zero or over
 *             kMvMaxPartBytes (resynchronises on the next line that starts with "--")
 *   cut       the stream ended inside a part (reset() while a body was open)
 *
 * PURE C++: no ESP-IDF, no allocation.  Host-tested by env native_mv_split.
 */
#ifndef MV_SPLIT_H
#define MV_SPLIT_H

#include <cstddef>
#include <cstdint>

static constexpr size_t kMvMaxPartBytes = 4u * 1024u * 1024u;   /* sanity bound on Content-Length */
static constexpr size_t kMvHeaderLine = 256;

/* X-Capture-Time: ISO 8601 UTC as the camera service writes it ("2026-12-25T00:07:14.845Z": a date that exists, 'T' or a
 * space, a time, an optional fraction of at least one digit, an optional Z), or plain seconds since 1970 (digits, and a
 * fraction).  White space round it is ignored.  Returns seconds since 1970 (UTC), or -1 if the text is neither (a month
 * or day that does not exist, a time zone other than Z, anything after the figure). */
double mv_parse_capture_time(const char* text);

struct MvPartInfo {
    int64_t sequence = -1;         /* X-Sequence (digits only), -1 if absent or unreadable */
    double capture_time = -1.0;    /* X-Capture-Time in seconds since 1970 (see mv_parse_capture_time), -1 if absent or unreadable */
    size_t length = 0;             /* Content-Length */
};

struct MvSplitCounters {
    uint32_t pictures = 0;   /* complete, well-formed, delivered */
    uint32_t oversize = 0;
    uint32_t broken = 0;
    uint32_t header = 0;     /* bad header block or line */
    uint32_t cut = 0;
    uint64_t bytes = 0;      /* bytes of delivered pictures */
};

/* The sink: where a picture's bytes go.  begin() is asked for a buffer for a
 * part of `len` bytes: return nullptr to skip it (the splitter then counts it
 * as oversize when len > cap, else as skipped-by-sink and skips the bytes).
 * end() is called with ok=true only for a complete well-formed picture; with
 * ok=false the buffer was written but its content must be thrown away. */
struct MvSink {
    uint8_t* (*begin)(void* user, const MvPartInfo& info, size_t* cap);
    void (*end)(void* user, const MvPartInfo& info, size_t len, bool ok);
    void* user;
    /* a part longer than this is skipped by length without asking begin() for a buffer
     * (so a picture too big for the buffers never disturbs the one waiting there) */
    size_t max_len = (size_t)-1;
};

class MvSplitter {
public:
    explicit MvSplitter(const MvSink& sink) : _sink(sink) { reset_state(); }

    /* Push bytes; any chunking. */
    void feed(const uint8_t* data, size_t n);

    /* The stream ended or restarted (new connection).  A part that was open is
     * counted as cut and discarded. */
    void reset();

    const MvSplitCounters& counters() const { return _c; }
    void clear_counters() { _c = MvSplitCounters(); }

private:
    enum class St : uint8_t { Boundary, Headers, Body, Skip, Trailer };

    void reset_state();
    void on_line();            /* a complete line in _line (CR stripped) */
    void finish_headers();
    void finish_body();

    MvSink _sink;
    MvSplitCounters _c;
    St _st = St::Boundary;
    char _line[kMvHeaderLine];
    size_t _ll = 0;
    bool _line_over = false;   /* current line exceeded the buffer: dropped to its LF */

    MvPartInfo _info;
    bool _have_len = false;
    bool _len_bad = false;     /* the length was given badly or twice: the part has no usable length */
    uint8_t* _buf = nullptr;   /* sink buffer for the open body, nullptr while skipping */
    size_t _cap = 0;
    size_t _got = 0;           /* body bytes taken so far */
    size_t _skip_left = 0;
    uint8_t _tail[2] = {0, 0}; /* last two body bytes (the EOI marker FF D9 is checked on them) */
    uint8_t _head[2] = {0, 0}; /* first two body bytes (the SOI marker FF D8) */
};

#endif /* MV_SPLIT_H */
