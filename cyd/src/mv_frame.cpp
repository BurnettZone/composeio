/* mv_frame.cpp -- see mv_frame.h. */
#include "mv_frame.h"

static uint32_t rd32(const uint8_t* p) { return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24); }
static uint64_t rd64(const uint8_t* p) { return (uint64_t)rd32(p) | ((uint64_t)rd32(p + 4) << 32); }
static uint16_t rd16(const uint8_t* p) { return (uint16_t)(p[0] | (p[1] << 8)); }

MvFrameVerdict mv_frame_decode_head(const uint8_t* p, size_t head_len, size_t total, size_t max_frame_bytes,
                                    MvFrameHeader* h, size_t* codec_offset) {
    if (!p || total < kMvFrameHeaderMin || head_len < kMvFrameHeaderMin) return MvFrameVerdict::Malformed;
    if (p[0] != 0x43 || p[1] != 0x4D || p[2] != 0x45 || p[3] != 0x44) return MvFrameVerdict::Malformed;   /* "CMED" */
    if (p[4] != 1) return MvFrameVerdict::Malformed;
    const size_t hl = p[5];
    if (hl < kMvFrameHeaderMin || hl >= total) return MvFrameVerdict::Malformed;   /* hl == total: no codec bytes */
    if (max_frame_bytes && total - hl > max_frame_bytes) return MvFrameVerdict::Oversize;
    if (h) {
        h->version = p[4];
        h->header_length = p[5];
        h->sequence = rd32(p + 6);
        h->capture_ms = rd64(p + 10);
        h->present_at_ms = rd64(p + 18);
        h->flags = rd16(p + 26);
    }
    if (codec_offset) *codec_offset = hl;
    return MvFrameVerdict::Ok;
}

MvFrameVerdict mv_frame_decode(const uint8_t* p, size_t n, size_t max_frame_bytes,
                               MvFrameHeader* h, const uint8_t** codec, size_t* codec_len) {
    size_t off = 0;
    const MvFrameVerdict v = mv_frame_decode_head(p, n, n, max_frame_bytes, h, &off);
    if (v != MvFrameVerdict::Ok) return v;
    if (codec) *codec = p + off;
    if (codec_len) *codec_len = n - off;
    return v;
}

bool MvFrameOrder::newer(uint32_t seq) const {
    if (!_have) return true;
    const uint32_t d = seq - _last;                  /* modulo 2^32 */
    return d >= 1 && d <= 0x7FFFFFFFu;
}

MvFrameVerdict MvFrameReceiver::head(const uint8_t* p, size_t head_len, size_t total, MvFrameHeader* h, size_t* codec_offset) {
    MvFrameHeader hh;
    const MvFrameVerdict v = mv_frame_decode_head(p, head_len, total, _max, &hh, codec_offset);
    if (v == MvFrameVerdict::Malformed) { ++_c.received; ++_c.dropped_malformed; return v; }
    if (v == MvFrameVerdict::Oversize) { ++_c.received; ++_c.dropped_oversize; return v; }
    if (!_order.newer(hh.sequence)) { ++_c.received; ++_c.dropped_out_of_order; return MvFrameVerdict::OutOfOrder; }
    if (h) *h = hh;
    return MvFrameVerdict::Ok;
}

void MvFrameReceiver::complete(const MvFrameHeader& h) {
    ++_c.received;
    ++_c.accepted;
    if (h.present_at_ms) ++_c.present_at_degraded;
    _order.accept(h.sequence);
}

void MvFrameReceiver::broken() {
    ++_c.received;
    ++_c.dropped_malformed;
}

MvFrameVerdict MvFrameReceiver::receive(const uint8_t* p, size_t n, MvFrameHeader* h, const uint8_t** codec, size_t* codec_len) {
    MvFrameHeader hh;
    size_t off = 0;
    const MvFrameVerdict v = head(p, n, n, &hh, &off);
    if (v != MvFrameVerdict::Ok) return v;
    complete(hh);
    if (h) *h = hh;
    if (codec) *codec = p + off;
    if (codec_len) *codec_len = n - off;
    return v;
}
