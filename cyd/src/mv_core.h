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
 *   MvLane                          what the screen says (NO WI-FI, NO BUS, NO SIGNAL, UNSUPPORTED), from the widget's own
 *                                   look at its pictures and the platform's freshness; first match wins.
 *   MvWatchdog, MvAge, MvBackoff    the stall check of the two tasks, the age of a picture on the glass, the reconnect delays.
 *
 * Text is read with bus_json_text.h (escapes, UTF-8, whole or refused); there is no second string reader here.
 * Recursion: none.  What is open while a text is checked is a count and a bit for each level (64 bytes), so no nesting is refused for
 * being deep.
 *
 * STACK.  The reader's own frames are small.  What it needs besides is the url being checked (up to kMvDescMax + 1 bytes),
 * and that is the caller's: an MvParseWork handed in.  The deepest chain of calls, as static frames from the compiler
 * (-fstack-usage and -fcallgraph-info=su with the flags PlatformIO gave the cyd and waveshare_c6 builds, -Og; the library
 * functions it calls are not in the figures: strtod, at a shallower place, has a frame of 176 bytes on the Xtensa chip and
 * 208 on the RISC-V one).  What the figures leave out: those library calls (strtod, and strlen, memcmp, memchr, strcmp and strcspn,
 * and libgcc's soft-float routines), and the frames of net_url.cpp, which was compiled apart from mv_core.cpp: its functions have
 * frames of at most 64 bytes, and they are called from read_variant at the place where read_transport's chain, which is deeper,
 * also starts.  Nothing here was measured on a chip:
 *                                              Xtensa (cyd)    RISC-V (waveshare_c6)
 *   mv_desc_parse(..., work)                       1,440 bytes     1,264 bytes
 *   MvDescKeeper::on_bus                           1,488           1,296
 *   MvDescKeeper::load_stored (mv_desc_unpack)     1,536           1,328
 *   mv_desc_parse without a work area              2,480           2,304      (the url, 1 KB, is on the stack then)
 *   mv_desc_parse(const char*, env, out)           2,512           2,320      (the C string form: the form without a work area, and its own frame)
 *   mv_desc_unpack without a work area             4,176           3,984      (both buffers on the stack: for host tests)
 * The keeper holds its own work area (MvParseWork, 2.6 KB of the 3.3 KB of an MvDescKeeper), so on_bus and load_stored need
 * the figures of the first three rows on the task that calls them, beside what that task uses itself.  A call of on_bus does
 * NOT belong in a task with little stack, the MQTT task of a small board included, unless there is room for these 1.5 KB; the
 * forms without a work area do not belong on any small task.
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
 * refused as Unsupported.  Python's reader takes up to 4096 bytes of compact JSON: this is the first of two differences,
 * the 1024-byte rule.
 * The second, the LONG-KEY RULE: a repeated key the reader cannot hold whole (more than 95 bytes decoded) is compared by its
 * spelling, so under a foreign schema a repeat spelled two ways is not seen.  (Keys are compared decoded, by length and bytes,
 * in two buffers of 96 bytes, an escaped NUL being a byte like any other; a longer key is compared by its spelling because there
 * is no second string reader to step through two literals.)  It shows only under a foreign schema, where the keys are not read
 * (under this schema an unknown key is Bad anyway), so a device that cannot play the description is told Unsupported where Python
 * says Bad.  The two rules are the only ones: python/scripts/gen_mv_desc_corpus_header.py names each as a function of the text
 * (EXCEPTIONS), and a difference to Python that neither explains fails the check. */
static constexpr size_t kMvDescMax = 1024;
static constexpr size_t kMvIdMax = 33;          /* an id or a lane: 1 to 32 characters, with its terminator */
static constexpr size_t kMvUrlMax = 513;        /* a url of the description: at most 512 characters, with its terminator */
static constexpr int kMvMaxVariants = 8;
static constexpr int kMvJsonDepth = (int)(kMvDescMax / 2);   /* the deepest nesting a well formed text of kMvDescMax bytes can have (2 bytes a level); the description's own is 4 */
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

/* The room the reader needs beyond its own small frames: the url being checked, the description that mv_desc_unpack writes out
 * from a stored record, and the one the keeper has just read.  The caller supplies it, so that the stack stays small (see STACK
 * at the top).  One reader at a time may use one work area. */
struct MvParseWork {
    char text[kMvDescMax + 1];     /* mv_desc_unpack: the stored fields written out as a description */
    char url[kMvDescMax + 1];      /* the url, or the broker, of a variant being checked */
    MvDescriptor d;                /* MvDescKeeper: the description just read, until it is known to be good */
};

/* Reads the description text[0 .. len), which is followed by a NUL (as every bus text is).  Order of the checks:
 *   1  more than kMvDescMax bytes: Unsupported.
 *   2  a NUL inside the text, or text that is not well-formed UTF-8: Bad.
 *   3  empty, "null" or an empty object, with white space (space, tab, carriage return, line feed: no other character)
 *      round it and inside the braces: Gone.
 *   4  the whole text is read as JSON (RFC 8259 and, as Python's json module does, the tokens NaN, Infinity and
 *      -Infinity); a duplicate key at any depth, a surrogate escape on its own in any string, or anything after the
 *      value: Bad.  The top level must be an object.  Nesting is not limited (the text is: step 1).
 *   5  SCHEMA FIRST: of a text that step 4 found whole, a `schema` that is not the text composeio.media/1 is Unsupported,
 *      whatever the other keys hold or lack and wherever `schema` stands in the text.  A text that step 4 refused is Bad
 *      under any schema, and one over 1024 bytes was Unsupported at step 1 for its size.  No `schema` at all is Bad.
 *   6  exactly the four keys, each of its type and range; 1 to 8 variants of exactly the seven keys, unique ids, a
 *      transport of its kind, a url that passes the checks of spec 108: any failure is Bad and nothing is returned
 *      (the caller keeps what it had).
 *   7  the variants that fit `env` are the candidates: jpeg, a built kind, a size and a frame size within the
 *      envelope, and for http-mjpeg an address that net_parse_http_url reads whose numeric host passes
 *      net_address_allowed (every other http-mjpeg variant is dropped BEFORE the choice).  The candidate with the
 *      largest area wins, then the highest max_fps, then the earliest.  None: Unsupported.
 * On Ok `out` is the chosen variant with `live` set; otherwise `out` is empty. */
MvDescStatus mv_desc_parse(const char* text, size_t len, const MvEnvelope& env, MvDescriptor& out);
/* The same with the work area given: the stack use is the small figure of "Stack" below. */
MvDescStatus mv_desc_parse(const char* text, size_t len, const MvEnvelope& env, MvDescriptor& out, MvParseWork& work);
/* The same for a C string (its length is found with strnlen, so a text over kMvDescMax bytes is Unsupported).  nullptr: Gone.
 * This form puts a work area on the stack: see the figure in "STACK" above. */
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
bool mv_desc_unpack(const uint8_t* buf, size_t n, const MvEnvelope& env, MvDescriptor& out, bool* present, MvParseWork& work);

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

/* Which task calls what: on_bus from the task that receives the bus value, load_stored once at start (before the bus has
 * spoken), take_store from the task that writes the scene's copy; every other method from any task.  Every method takes
 * the lock, so any task may call any of them; each reads or writes a whole description, never half of one. */
class MvDescKeeper {
public:
    explicit MvDescKeeper(const MvEnvelope& env, const MvLockOps* lock = nullptr) : _lock(lock), _env(env) {}

    /* A bus value arrived for the description name (NUL-terminated).  Bad keeps the last good description (stored or
     * from the bus) and counts. */
    MvDescEvent on_bus(const char* text);
    /* At start: the copy stored beside the scene.  Ignored (and false) if the bus has already spoken or the record is
     * not valid.  The bus has spoken with ANY value it sent, a withdrawal included: if the bus says Gone (or Bad) before this
     * is called, the stored copy is ignored, and a stored copy that holds a description stays as it was in the store, since
     * a Gone with nothing present marks nothing to write.  Call this first, at start, before the bus task runs. */
    bool load_stored(const uint8_t* buf, size_t n);

    bool present() const;
    bool supported() const;                  /* present and playable */
    bool running() const;                    /* present, playable and `live`: a source is to run */
    uint32_t generation() const;             /* +1 whenever the feed to use, or whether it runs, changes */
    bool snapshot(MvDescriptor& d, uint32_t& gen) const;   /* false if none */

    /* The record to persist, once per change.  false if nothing to write. */
    bool take_store(uint8_t* buf, size_t cap, size_t* n);

    uint32_t bad_count() const;
    uint32_t changes() const;
    bool bus_has_spoken() const;

private:
    const MvLockOps* _lock;
    MvEnvelope _env;
    MvDescriptor _d;
    MvParseWork _work;               /* on_bus and load_stored read with it: they are not called at the same time */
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
 * begins.
 *
 * TWO SIDES, AND WHICH MAY CALL WHAT.  One task writes (the source's), one task uses (the draw loop); each method says
 * which.  The rule that holds it together: THE WRITER'S SIDE NEVER FREES THE PICTURE IN USE.  The user decodes the bytes
 * that current() gave it after the lock is let go, so the buffer behind them must stay out of the writer's hands until
 * the user itself says it is done: its next call of current(), adopt() or adopt_checked() (or its own drop_current()).
 * Whatever the writer's side wants gone (ask_drop) is therefore REMEMBERED, and the user's side carries it out at that
 * next call; until then begin_write() does not give the buffer out.  After such a drop nothing of the old stream is
 * shown: current() answers nullptr (and current_info() false) from the moment it was asked, and the next picture the user
 * adopts is one written after it.
 *
 *   writer side only : begin_write, end_write, ask_drop
 *   user side only   : adopt, adopt_checked, current, current_info, drop_current
 *   either side      : ready, drop_ready, stats, capacity, count (each under the lock)
 *
 * The pointer current() returns is good until the user's next call of current, adopt, adopt_checked or drop_current,
 * and the bytes behind it do not change meanwhile.  One writer and one user at a time: two writers, or two users, are
 * not supported. */
struct MvSlotStats { uint32_t written = 0, replaced = 0, adopted = 0, aborted = 0, rejected = 0; };

class MvSlots {
public:
    MvSlots(uint8_t* b0, uint8_t* b1, uint8_t* b2 /* nullptr: two buffers */, size_t cap,
            const MvLockOps* lock = nullptr);

    size_t capacity() const { return _cap; }
    int count() const { return _n; }

    /* ---- the writer's side (the source's task) ---- */
    uint8_t* begin_write();                      /* never the picture in use, whatever has been asked to drop */
    void end_write(size_t len, bool ok, const MvFrameInfo* info = nullptr);   /* info: the picture's times, kept with it */
    /* The stream ended or changed.  The finished picture that waits goes now (counted as replaced).  The picture in use
     * is NOT freed: the drop is remembered and the user's side carries it out at its next call; until then the buffer
     * is not given to the writer.  A picture half written is the writer's own to abort first (end_write(0, false)). */
    void ask_drop();

    /* ---- the user's side (the draw task) ---- */
    bool adopt();                                /* a finished picture becomes the one in use (a remembered drop is carried out first) */
    /* adopt only if check() accepts the finished picture (run under the lock, so the writer cannot touch it
     * meanwhile); a picture that fails is dropped and counted as rejected */
    typedef bool (*CheckFn)(void* user, const uint8_t* data, size_t len);
    bool adopt_checked(CheckFn check, void* user);
    const uint8_t* current(size_t* len);         /* nullptr until the first adopt, and after a drop; carries out a remembered drop */
    bool current_info(MvFrameInfo* out) const;   /* the times of the picture in use; false if none or if a drop was asked */
    void drop_current();                         /* forget the one in use now (the user is done with its bytes) */

    /* ---- either side ---- */
    bool ready() const;                          /* a finished picture waits to be adopted */
    void drop_ready();                           /* forget a finished picture that waits (counted as replaced) */
    MvSlotStats stats() const;

private:
    void carry_out_drop();           /* lock held */
    uint8_t* _b[3];
    int _n;
    size_t _cap;
    size_t _len[3] = {0, 0, 0};
    MvFrameInfo _info[3];
    int _cur = -1, _ready = -1, _writing = -1;
    bool _drop_asked = false;        /* ask_drop() while a picture was in use: the user's side frees it at its next call */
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

/* The source's side of the buffers.  EVERY method of MvIntake is the writer's side, to be called from the source's task and
 * from no other (the counters received() and refused() may be read from any task).  None of them frees the picture in
 * use: drop_all() asks, and the draw task's next call of MvSlots::current, adopt or adopt_checked carries it out. */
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
    /* the source was stopped or changed: no picture of it is shown or kept.  The one that waits goes now; the one in use
     * is asked to go (MvSlots::ask_drop): the user's side frees it at its next call, and until then it is not written. */
    void drop_all() { _slots->ask_drop(); }
    size_t capacity() const { return _slots->capacity(); }

    uint32_t received() const { return _received.load(); }
    uint32_t refused() const { return _refused.load(); }
    /* Informational, for logs: written by the source's task and to be read by that task only.  A 64-bit field is not read
     * atomically on a 32-bit chip, and none of these three is under the lock. */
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

/* ------------------------------------------------------------------ */
/* What the screen says                                                */
/* ------------------------------------------------------------------ */
enum class MvLaneKind : uint8_t {
    Starting,      /* link and description are there, no picture yet, within no_signal_after_ms */
    Live,          /* a good picture inside no_signal_after_ms */
    NoWifi,        /* black, "NO WI-FI <s>s" */
    NoBus,         /* black, "NO BUS": no description, stored or on the bus */
    NoSignal,      /* black, "NO SIGNAL <s>s": the source or its server is gone, nothing decodable, or the stream is not live */
    Unsupported,   /* black, "UNSUPPORTED" */
};

struct MvLaneView {
    MvLaneKind kind = MvLaneKind::Starting;
    bool black = true;       /* the picture is not shown (and not decoded) */
    bool bus_note = false;   /* picture stays, "NO BUS" over it: bus down or its state stale */
    uint32_t secs = 0;       /* how long: NoWifi since the link went, NoSignal since the last good picture (or since the stream stopped) */
};

/* The first of these that holds is what the screen says: no link, no description, a description nothing here can play,
 * a stream that is not live, no picture within no_signal_after_ms, a picture.  An old picture is never shown as live. */
class MvLane {
public:
    /* no_signal_after_ms: the default is 2000.  bus_grace_ms: a bus that is not believable for less than this is not yet
     * reported (a start waits for the first retained state). */
    explicit MvLane(uint32_t no_signal_after_ms = 2000, uint32_t bus_grace_ms = 3000)
        : _after(no_signal_after_ms), _grace(bus_grace_ms) {}

    void set_no_signal_after(uint32_t ms) { _after = ms; }
    /* The widget's clock starts here: the link is down until set_link says otherwise. */
    void start(uint32_t now) { _link_since = _epoch = _bus_bad_since = _live_since = now; }

    void set_link(bool up, uint32_t now);
    void set_descriptor(bool present, bool supported, uint32_t now);   /* call when it changes */
    /* `live` of the description: false says NO SIGNAL from `now` on (no source runs, nothing is shown); true starts the
     * wait for a first picture again. */
    void set_live(bool live, uint32_t now);
    void new_feed(uint32_t now);                      /* the feed to play changed: the clock for "no picture" restarts */
    void picture_good(uint32_t now);                  /* a picture was decoded to its last row */
    void picture_adopted(uint32_t now);               /* a new picture is taken for drawing (not yet known good) */
    void picture_bad(uint32_t now);                   /* the picture taken last could not be decoded */
    void set_bus_ok(bool ok, uint32_t now);

    MvLaneView view(uint32_t now) const;
    /* The words for the scene's label ("" when there are none). */
    static void words(const MvLaneView& v, char* out, size_t cap);

    uint32_t last_good_ms() const { return _last_good; }
    bool ever_good() const { return _ever_good; }

private:
    uint32_t _after, _grace;
    bool _link = false;
    uint32_t _link_since = 0;
    bool _present = false, _supported = false;
    bool _live = true;
    uint32_t _live_since = 0;
    uint32_t _epoch = 0;            /* when "no picture" started counting */
    uint32_t _last_good = 0;
    bool _ever_good = false;
    uint32_t _last_adopt = 0, _last_bad = 0;
    bool _adopt_valid = false, _bad_valid = false;
    bool _bus_ok = true;
    uint32_t _bus_bad_since = 0;
};

/* ------------------------------------------------------------------ */
/* The watchdog                                                        */
/* ------------------------------------------------------------------ */
/* The watchdog restarts the widget when the draw loop or the picture task stalls for 10 s (a stalled feed is no hang).
 * Two heartbeats, written by the two tasks, read by a third that decides.  A heartbeat is the TASK'S OWN LOOP going
 * round (the picture task beats at every pass of its loop, in every wait and every bounded socket step), never "a
 * picture arrived": a feed that has stopped sending is a NO SIGNAL, not a hang.  A known long step of the draw loop
 * (a blocking configuration fetch with its own time-out) announces itself with expect_busy().  Disarmed until the
 * widget exists and has run; times are a 32-bit millisecond clock that may wrap. */
enum class MvWdVerdict : uint8_t { Ok, DrawStalled, PictureStalled };

class MvWatchdog {
public:
    static constexpr uint32_t kStallMs = 10000;
    explicit MvWatchdog(uint32_t stall_ms = kStallMs) : _stall(stall_ms) {}

    void arm(uint32_t now) { _draw = now; _pic = now; _draw_extra = 0; _armed = true; }
    void disarm() { _armed = false; }
    void beat_draw(uint32_t now) { _draw = now; _draw_extra = 0; }
    void beat_picture(uint32_t now) { _pic = now; }
    /* the draw loop is about to block for up to `ms` (a step with its own time-out): not a stall until then */
    void expect_busy(uint32_t now, uint32_t ms) { _draw = now; _draw_extra = ms; }

    MvWdVerdict check(uint32_t now) const {
        if (!_armed) return MvWdVerdict::Ok;
        if ((int32_t)(now - _draw.load()) >= (int32_t)(_stall + _draw_extra.load())) return MvWdVerdict::DrawStalled;
        if ((int32_t)(now - _pic.load()) >= (int32_t)_stall) return MvWdVerdict::PictureStalled;
        return MvWdVerdict::Ok;
    }
    bool armed() const { return _armed; }
    uint32_t stall_ms() const { return _stall; }
    static const char* reason(MvWdVerdict v) {
        return v == MvWdVerdict::DrawStalled ? "draw loop stalled" : v == MvWdVerdict::PictureStalled ? "picture task stalled" : "ok";
    }

private:
    uint32_t _stall;
    std::atomic<bool> _armed{false};
    std::atomic<uint32_t> _draw{0}, _pic{0}, _draw_extra{0};
};

/* ------------------------------------------------------------------ */
/* Age of a picture on the glass                                       */
/* ------------------------------------------------------------------ */
/* Age = the wall clock when the picture is on the glass minus the source's capture time.  The wall clock is SNTP on the
 * chip: with no clock there is NO age (not a wrong figure): the counters say how many pictures had none.  A negative age
 * beyond clock-sync noise, or one beyond a minute, means the two clocks disagree, which is not an age either.  Lag = the
 * receiver's own clock from the picture's last byte to the glass (no wall clock needed).
 * Size: MvAge holds two histograms of kBins counters of 4 bytes (808 bytes) beside MvAgeStats; the test prints sizeof. */
struct MvAgeStats {
    uint32_t pictures = 0;         /* pictures put on the glass */
    uint32_t known = 0;            /* of them with an age */
    uint32_t no_clock = 0;         /* no wall clock yet (SNTP): age null */
    uint32_t no_capture = 0;       /* the source gave no capture time: age null */
    uint32_t clock_skew = 0;       /* the clocks disagree (negative or over a minute): age null */
    bool last_known = false;
    uint32_t last_ms = 0;          /* meaningful only when last_known */
    uint32_t max_ms = 0;
    uint64_t sum_ms = 0;
    uint32_t under80 = 0, under160 = 0, under320 = 0, over = 0;   /* known ages by bucket */
    uint32_t lag_last_ms = 0, lag_max_ms = 0, lag_under80 = 0;
    uint64_t lag_sum_ms = 0;
    uint32_t gap_max_ms = 0;       /* longest time between two pictures on the glass, since the start */
    uint32_t win_pictures = 0;     /* pictures on the glass since take_window() */
    uint32_t win_gap_max_ms = 0;   /* longest gap since take_window() */
};

class MvAge {
public:
    static constexpr double kSkewNegativeS = 0.050;     /* sync noise allowed below zero */
    static constexpr double kSkewOverS = 60.0;
    static constexpr uint32_t kBinMs = 10;             /* percentile bins: 10 ms wide, the last one is "1000 ms or more" */
    static constexpr uint32_t kBins = 101;
    /* wall_now_s < 0: no clock. */
    void on_glass(const MvFrameInfo& info, uint32_t glass_ms, double wall_now_s);
    const MvAgeStats& stats() const { return _s; }
    /* the figure under which p (0..1) of the known ages / of the lags fell: the UPPER edge of the 10 ms bin; 0 with none */
    uint32_t age_percentile_ms(double p) const { return percentile(_age_hist, _s.known, p); }
    uint32_t lag_percentile_ms(double p) const { return percentile(_lag_hist, _s.pictures, p); }
    /* a window for a log line: pictures and longest gap since the last call (the overall figures go on) */
    void take_window() { _s.win_pictures = 0; _s.win_gap_max_ms = 0; }
private:
    static void bin(uint32_t* h, uint32_t ms) { const uint32_t b = ms / kBinMs; ++h[b >= kBins ? kBins - 1 : b]; }
    static uint32_t percentile(const uint32_t* h, uint32_t total, double p);
    MvAgeStats _s;
    bool _have_last = false;
    uint32_t _last_glass_ms = 0;
    uint32_t _age_hist[kBins] = {0};
    uint32_t _lag_hist[kBins] = {0};
};

/* ------------------------------------------------------------------ */
/* Reconnect                                                           */
/* ------------------------------------------------------------------ */
/* 250, 500, 1000, 2000, 4000, 5000, 5000 ...: retries for ever, never more than 5 s apart. */
class MvBackoff {
public:
    static constexpr uint32_t kMaxMs = 5000;
    uint32_t next_ms();
    void reset() { _step = 0; }
    uint32_t attempts() const { return _step; }
private:
    uint32_t _step = 0;
};

#endif /* MV_CORE_H */
