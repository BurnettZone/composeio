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

#endif /* MV_CORE_H */
