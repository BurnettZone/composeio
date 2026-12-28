/*
 * mv_frame.h -- the bus-lane frame header of ComposeIO spec 108 (IF-MEDIA-FRAME-HEADER), as pure C++.
 *
 * Layout (28 bytes, little endian, read byte by byte so no field is ever read through a cast pointer):
 *   0 magic "CMED" | 4 header_version u8 (1) | 5 header_length u8 (>= 28) | 6 sequence u32
 *   10 capture_ms u64 | 18 present_at_ms u64 (0 = none) | 26 flags u16 (reserved, ignored)
 * The codec bytes follow the header_length bytes of header.
 * Rules of receipt, in this order:
 *   1 malformed   payload < 28, wrong magic, version != 1, header_length < 28 or > payload, no codec bytes
 *   2 oversize    codec bytes > the variant's max_frame_bytes
 *   3 out of order  sequence not newer than the last one accepted, in serial arithmetic
 *                   (sequence - last, modulo 2^32, between 1 and 2^31 - 1); the first frame, and the first
 *                   one after reset_order() (a stall), are always newer
 *   4 accepted
 * A frame comes in pieces on the chip (the transport hands over a message in fragments), so the rules are asked
 * head first: head() takes the first 28 bytes and the length of the whole message, and decides rules 1 to 3 before a
 * byte of the picture is stored.  complete() says the picture is whole in its buffer.  A message that was begun and
 * did not arrive whole is counted with broken().
 *
 * Counters (spec 108, REQ-MEDIA-FRAME-DELIVERY): received = accepted + dropped_malformed + dropped_oversize +
 * dropped_out_of_order, after every step.  A frame is counted when it is decided, not while it is on its way.
 * `accepted` is a frame that was taken into a buffer (the spec's `delivered` is a frame taken out of it).
 * present_at_degraded counts accepted frames with a present_at_ms that is not 0: on a lane that does not share a clock
 * the field is not acted on.
 */
#ifndef MV_FRAME_H
#define MV_FRAME_H

#include <cstddef>
#include <cstdint>

static constexpr size_t kMvFrameHeaderMin = 28;

struct MvFrameHeader {
    uint8_t version = 0;
    uint8_t header_length = 0;
    uint32_t sequence = 0;
    uint64_t capture_ms = 0;
    uint64_t present_at_ms = 0;
    uint16_t flags = 0;
};

enum class MvFrameVerdict : uint8_t { Ok, Malformed, Oversize, OutOfOrder };

/* Rules 1 and 2 on the first bytes of a message of `total` bytes: head[0 .. head_len) holds at least the 28 bytes of the
 * header (or all of a shorter message, which is malformed).  max_frame_bytes 0: no limit.  On Ok *h is the header and
 * `*codec_offset` is where the codec bytes begin. */
MvFrameVerdict mv_frame_decode_head(const uint8_t* head, size_t head_len, size_t total, size_t max_frame_bytes,
                                    MvFrameHeader* h, size_t* codec_offset);

/* Rules 1 and 2 on a whole payload.  On Ok: *codec points into payload, *codec_len its length. */
MvFrameVerdict mv_frame_decode(const uint8_t* payload, size_t n, size_t max_frame_bytes,
                               MvFrameHeader* h, const uint8_t** codec, size_t* codec_len);

/* Rule 3. */
class MvFrameOrder {
public:
    bool newer(uint32_t seq) const;           /* would this sequence be accepted? */
    void accept(uint32_t seq) { _last = seq; _have = true; }
    void reset() { _have = false; }           /* a stall: the next frame is newer */
private:
    uint32_t _last = 0;
    bool _have = false;
};

struct MvFrameCounters {
    uint32_t received = 0, accepted = 0, dropped_malformed = 0, dropped_oversize = 0, dropped_out_of_order = 0;
    uint32_t present_at_degraded = 0;         /* of the accepted frames: not part of the sum */
};

/* Rules 1 to 4 with the counters of the spec. */
class MvFrameReceiver {
public:
    explicit MvFrameReceiver(size_t max_frame_bytes) : _max(max_frame_bytes) {}

    /* Rules 1 to 3 for a message that begins with head[0 .. head_len) and is `total` bytes long.  A drop is counted at
     * once (received and its dropped_ counter).  Ok counts nothing yet: the frame is on its way. */
    MvFrameVerdict head(const uint8_t* head, size_t head_len, size_t total, MvFrameHeader* h, size_t* codec_offset);
    /* The frame that head() passed is whole in its buffer: received, accepted, the order memory moves. */
    void complete(const MvFrameHeader& h);
    /* The frame that head() passed did not arrive whole (the connection dropped, a fragment was out of place): it is
     * malformed, and the order memory does not move. */
    void broken();
    /* All four rules on a whole payload. */
    MvFrameVerdict receive(const uint8_t* payload, size_t n, MvFrameHeader* h, const uint8_t** codec, size_t* codec_len);

    void reset_order() { _order.reset(); }
    /* a new stream (another variant) has another limit; the counters go on */
    void set_max_frame_bytes(size_t max_frame_bytes) { _max = max_frame_bytes; }
    const MvFrameCounters& counters() const { return _c; }
private:
    size_t _max;
    MvFrameOrder _order;
    MvFrameCounters _c;
};

#endif /* MV_FRAME_H */
