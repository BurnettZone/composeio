/*
 * mv_core.h -- the decisions of the camera picture logic, as pure C++ (no ESP-IDF, no allocation).
 *
 * What a stream looks like on the bus is ComposeIO spec 108: IF-MEDIA-STREAM-DESCRIPTION and IF-MEDIA-VARIANT
 * (schema composeio.media/1).  The rules of the leaf's choice are CMP-MEDIA-VARIANT-CHOOSER.  Everything here is
 * decided with an injected clock and injected locks, so that it is proven on the host (env native_mv_core and the
 * envs beside it) before it meets a radio.  Nothing on a board links this code yet.
 *
 *   MvDescriptor / mv_desc_parse    the description read from the bus: strict and whole, never a partly valid
 *                                   object.  Of the variants that fit the caller's MvEnvelope the one with the largest
 *                                   area wins, then the highest max_fps, then the earliest.
 *   mv_desc_pack / mv_desc_unpack   the copy "stored beside the scene": a start without the bus uses it.
 *   MvDescKeeper                    good / bad / changed / stopped / gone, and the stored copy.
 *   MvSlots / MvIntake              the picture buffers: newest wins, nothing queued; the one cut between a source of
 *                                   pictures and the widget.
 *
 * Text is read with bus_json_text.h (escapes, UTF-8, whole or refused); there is no second string reader here.
 * Recursion: the one recursive function (skipping a value the description does not use) stops at kMvJsonDepth.
 */
#ifndef MV_CORE_H
#define MV_CORE_H

#include <atomic>
#include <cstddef>
#include <cstdint>

/* ------------------------------------------------------------------ */
/* Locks: two tasks touch the slots and the descriptor.                */
/* ------------------------------------------------------------------ */
struct MvLockOps {
    void (*lock)(void* user);
    void (*unlock)(void* user);
    void* user;
};
class MvGuard {
public:
    explicit MvGuard(const MvLockOps* o) : _o(o) { if (_o && _o->lock) _o->lock(_o->user); }
    ~MvGuard() { if (_o && _o->unlock) _o->unlock(_o->user); }
    MvGuard(const MvGuard&) = delete;
    MvGuard& operator=(const MvGuard&) = delete;
private:
    const MvLockOps* _o;
};

/* ------------------------------------------------------------------ */
/* The description                                                     */
/* ------------------------------------------------------------------ */
/* A description is at most this many bytes of text (the room of the bus event that carries it); a larger one is
 * refused as Unsupported.  Python's reader takes up to 4096 bytes of compact JSON.  (The other place where the two
 * differ is the depth of nesting, step 4 below.) */
static constexpr size_t kMvDescMax = 1024;
static constexpr size_t kMvIdMax = 33;          /* an id or a lane: 1 to 32 characters, with its terminator */
static constexpr size_t kMvUrlMax = 513;        /* a url of the description: at most 512 characters, with its terminator */
static constexpr int kMvMaxVariants = 8;
static constexpr int kMvJsonDepth = 16;         /* nesting of arrays and objects, the description's own is 4 */
static constexpr uint32_t kMvFrameBytesCeiling = 16777216;   /* the largest max_frame_bytes the description allows */

enum class MvKind : uint8_t {
    None,       /* no variant was chosen */
    Http,       /* transport.kind http-mjpeg */
    Bus,        /* transport.kind bus: the media lane */
};

/* What this build can realize.  The caller's, not the display's: the largest picture, the most bytes of one frame,
 * and the kinds of transport that are built.  A frame cap of 0 means the ceiling the description allows. */
struct MvEnvelope {
    uint16_t max_width = 0;
    uint16_t max_height = 0;
    uint32_t max_frame_bytes = 0;
    bool http = false;       /* http-mjpeg is built */
    bool bus = false;        /* a lane transport is built: a bus variant may be chosen */
};

struct MvDescriptor {
    MvKind kind = MvKind::None;
    char variant[kMvIdMax] = {0};    /* id of the chosen variant */
    char lane[kMvIdMax] = {0};       /* kind Bus: the lane */
    char url[kMvUrlMax] = {0};       /* kind Http: "http://host[:port]/path", the whole address as published */
    uint16_t host_len = 0;           /* the host is url[7 .. 7 + host_len): a dotted quad, or a .local name */
    uint16_t port = 80;
    uint16_t path_off = 0;           /* the path (with its query) is url + path_off, and starts with '/' */
    bool numeric = false;            /* the host is a dotted quad */
    uint16_t width = 0, height = 0;
    float rate = 0.0f;               /* max_fps as published, information only */
    uint32_t max_frame_bytes = 0;
    bool live = true;                /* the producer says the stream is running (`live`) */
    bool supported = false;          /* a variant was chosen */
};

enum class MvDescStatus : uint8_t {
    Ok,            /* a variant was chosen (see `live`) */
    Unsupported,   /* a schema other than composeio.media/1, a text over kMvDescMax bytes, or no variant that fits */
    Gone,          /* empty text, "null" or "{}": the publisher withdrew it */
    Bad,           /* anything else that is refused: syntax, a missing or unknown key, a value out of range */
};

/* Reads the description text[0 .. len), which is followed by a NUL (as every bus text is).  Order of the checks:
 *   1  more than kMvDescMax bytes: Unsupported.
 *   2  a NUL inside the text, or text that is not well-formed UTF-8: Bad.
 *   3  empty, "null" or an empty object, with white space (space, tab, carriage return, line feed: no other character)
 *      round it and inside the braces: Gone.
 *   4  the whole text is read as JSON (RFC 8259 and, as Python's json module does, the tokens NaN, Infinity and
 *      -Infinity); a duplicate key at any depth, a surrogate escape on its own in any string, nesting beyond
 *      kMvJsonDepth (Python reads deeper: under a foreign schema it says Unsupported where this says Bad), or
 *      anything after the value: Bad.  The top level must be an object.
 *   5  SCHEMA FIRST: a `schema` that is not the text composeio.media/1 is Unsupported, whatever the other keys are,
 *      or are missing, and wherever `schema` stands in the text.  No `schema` at all is Bad.
 *   6  exactly the four keys, each of its type and range; 1 to 8 variants of exactly the seven keys, unique ids, a
 *      transport of its kind, a url that passes the checks of spec 108: any failure is Bad and nothing is returned
 *      (the caller keeps what it had).
 *   7  the variants that fit `env` are the candidates: jpeg, a built kind, a size and a frame size within the
 *      envelope, and for http-mjpeg an address that net_parse_http_url reads whose numeric host passes
 *      net_address_allowed (every other http-mjpeg variant is dropped BEFORE the choice).  The candidate with the
 *      largest area wins, then the highest max_fps, then the earliest.  None: Unsupported.
 * On Ok `out` is the chosen variant with `live` set; otherwise `out` is empty. */
MvDescStatus mv_desc_parse(const char* text, size_t len, const MvEnvelope& env, MvDescriptor& out);
/* The same for a C string.  nullptr: Gone. */
MvDescStatus mv_desc_parse(const char* text, const MvEnvelope& env, MvDescriptor& out);
/* The host of a descriptor of kind Http, terminated; false if it does not fit `cap`. */
bool mv_desc_host(const MvDescriptor& d, char* out, size_t cap);
/* Same feed: kind, variant, size, frame size, address and lane.  `live`, `rate` and the publisher's time are not
 * part of it, so a new updated_at alone changes nothing. */
bool mv_desc_same_feed(const MvDescriptor& a, const MvDescriptor& b);

/* ------------------------------------------------------------------ */
/* The stored copy, and the keeper of the description                  */
/* ------------------------------------------------------------------ */
/* The copy "stored beside the scene": a start without the bus uses it.  Magic, state (none, a stream, or a description
 * that nothing here can play), the fields of the chosen variant, CRC-32.  Returns the byte count, 0 if cap is too small.
 * `d` nullptr is the stored "no description". */
static constexpr size_t kMvStoreMax = 4 + 1 + 1 + 1 + kMvIdMax + kMvUrlMax + 2 + 2 + 2 + 4 + 4;
size_t mv_desc_pack(const MvDescriptor* d, uint8_t* buf, size_t cap);
/* true when buf holds a valid record: CRC good, and its fields read again as a description that `env` can play (so a
 * record that this build could not have chosen is not used).  *present tells whether it holds a description.  A record
 * that fails any check is ignored: the caller starts as if nothing were stored. */
bool mv_desc_unpack(const uint8_t* buf, size_t n, const MvEnvelope& env, MvDescriptor& out, bool* present);

enum class MvDescEvent : uint8_t {
    Same,          /* nothing that the feed is built from changed (a new updated_at alone, or a new max_fps) */
    Changed,       /* a new stream to play */
    Unsupported,   /* a description that nothing here can play: UNSUPPORTED */
    Gone,          /* withdrawn */
    Bad,           /* refused: what was there stays */
    Loaded,        /* not returned by on_bus */
    Ignored,       /* not returned by on_bus */
    Stopped,       /* `live` false: no source is to run, the screen says NO SIGNAL, a held picture is dropped */
    Resumed,       /* `live` true again for the stream that was stopped: the source starts again */
};

class MvDescKeeper {
public:
    explicit MvDescKeeper(const MvEnvelope& env, const MvLockOps* lock = nullptr) : _lock(lock), _env(env) {}

    /* A bus value arrived for the description name (NUL-terminated).  Bad keeps the last good description (stored or
     * from the bus) and counts. */
    MvDescEvent on_bus(const char* text);
    /* At start: the copy stored beside the scene.  Ignored (and false) if the bus has already spoken or the record is
     * not valid. */
    bool load_stored(const uint8_t* buf, size_t n);

    bool present() const;
    bool supported() const;                  /* present and playable */
    bool running() const;                    /* present, playable and `live`: a source is to run */
    uint32_t generation() const;             /* +1 whenever the feed to use, or whether it runs, changes */
    bool snapshot(MvDescriptor& d, uint32_t& gen) const;   /* false if none */

    /* The record to persist, once per change.  false if nothing to write. */
    bool take_store(uint8_t* buf, size_t cap, size_t* n);

    uint32_t bad_count() const { return _bad; }
    uint32_t changes() const { return _changes; }
    bool bus_has_spoken() const { return _bus_spoke; }

private:
    const MvLockOps* _lock;
    MvEnvelope _env;
    MvDescriptor _d;
    bool _present = false;
    bool _bus_spoke = false;
    bool _store_dirty = false;
    uint32_t _gen = 0;
    uint32_t _bad = 0;
    uint32_t _changes = 0;
};

/* ------------------------------------------------------------------ */
/* The picture buffers: newest wins, nothing queued                    */
/* ------------------------------------------------------------------ */
/* What a source knows about one picture (see MvIntake). */
struct MvFrameInfo {
    int64_t sequence = -1;         /* the source's own count, -1 if none: wide enough for a 32-bit sequence that wraps */
    double capture_time = -1.0;    /* seconds since 1970 on the source's clock, -1 if none */
    uint32_t arrived_ms = 0;       /* the receiver's clock at the last byte */
};

/* Two or three buffers of equal size.  The writer (the source's task) takes one that is neither the picture in use nor a
 * finished one it can spare; a finished picture that the user did not take before the next one is finished is REPLACED
 * (counted as lost), never queued.  With two buffers the writer overwrites the finished one the moment a new picture
 * begins. */
struct MvSlotStats { uint32_t written = 0, replaced = 0, adopted = 0, aborted = 0, rejected = 0; };

class MvSlots {
public:
    MvSlots(uint8_t* b0, uint8_t* b1, uint8_t* b2 /* nullptr: two buffers */, size_t cap,
            const MvLockOps* lock = nullptr);

    size_t capacity() const { return _cap; }
    int count() const { return _n; }

    /* writer */
    uint8_t* begin_write();                      /* never the picture in use */
    void end_write(size_t len, bool ok, const MvFrameInfo* info = nullptr);   /* info: the picture's times, kept with it */
    /* user */
    bool adopt();                                /* a finished picture becomes the one in use */
    /* adopt only if check() accepts the finished picture (run under the lock, so the writer cannot touch it
     * meanwhile); a picture that fails is dropped and counted as rejected */
    typedef bool (*CheckFn)(void* user, const uint8_t* data, size_t len);
    bool adopt_checked(CheckFn check, void* user);
    const uint8_t* current(size_t* len) const;   /* nullptr until the first adopt */
    bool current_info(MvFrameInfo* out) const;   /* the times of the picture in use; false if none */
    bool ready() const;                          /* a finished picture waits to be adopted */
    void drop_current();                         /* forget the one in use (nothing shown from it any more) */
    void drop_ready();                           /* forget a finished picture that waits (counted as replaced) */

    MvSlotStats stats() const;

private:
    uint8_t* _b[3];
    int _n;
    size_t _cap;
    size_t _len[3] = {0, 0, 0};
    MvFrameInfo _info[3];
    int _cur = -1, _ready = -1, _writing = -1;
    const MvLockOps* _lock;
    MvSlotStats _s;
};

/* ------------------------------------------------------------------ */
/* The cut between a transport and the widget                          */
/* ------------------------------------------------------------------ */
/* Whatever carries pictures (an MJPEG stream over HTTP, or a bus lane with its own connection and binary frames) hands
 * over COMPLETE JPEGs through this one narrow interface: the picture, its size and its times.  Behind it are the buffers
 * (newest wins) and the band decoder; in front of it nothing of the widget is known.  A source either asks for a buffer
 * and writes into it (begin/end: no copy) or hands over a picture it already holds (deliver). */

/* true if data[0..len) is a baseline/extended JPEG of exactly w x h (SOI .. EOI, a SOF0/SOF1 seen) */
bool mv_jpeg_check(const uint8_t* data, size_t len, int w, int h);
/* the size from the first SOF; false for progressive (SOF2) or no SOF found */
bool mv_jpeg_size(const uint8_t* data, size_t len, int* w, int* h, bool* progressive);

class MvIntake {
public:
    MvIntake(MvSlots* slots, void (*wake)(void*), void* wake_user)
        : _slots(slots), _wake(wake), _wake_user(wake_user) {}

    uint8_t* begin(size_t* cap) { *cap = _slots->capacity(); return _slots->begin_write(); }
    void end(const MvFrameInfo& info, size_t len, bool ok);
    /* a complete picture the source holds: copied in if it fits and starts/ends as a JPEG */
    bool deliver(const uint8_t* jpeg, size_t len, const MvFrameInfo& info);
    /* the source's connection ended with a picture half written */
    void abort() { _slots->end_write(0, false); }

    uint32_t received() const { return _received.load(); }
    uint32_t refused() const { return _refused.load(); }
    /* Informational, for logs: written by the source's task.  A 64-bit field is not read atomically on a 32-bit chip. */
    int64_t last_sequence() const { return _last_seq; }
    uint32_t last_arrival_ms() const { return _last_arrival; }
    double last_capture_time() const { return _last_capture; }

private:
    MvSlots* _slots;
    void (*_wake)(void*);
    void* _wake_user;
    std::atomic<uint32_t> _received{0}, _refused{0};
    int64_t _last_seq = -1;
    uint32_t _last_arrival = 0;
    double _last_capture = -1.0;
};

#endif /* MV_CORE_H */
