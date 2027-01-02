/* Host test of the lane frame header (env native_mv_frame).  Exit 0 = all pass.
 * test/mv_frame_golden_generated.h holds frames as Python writes them, with the fields Python reads back, and the answers
 * of its serial arithmetic (python/scripts/gen_mv_frame_golden_header.py). */
#include "mv_frame.h"

#include "../test/mv_frame_golden_generated.h"

#include <cstdio>
#include <cstring>
#include <vector>
#include <cstdint>

static int fails = 0;
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++fails; } } while (0)

static std::vector<uint8_t> frame(uint32_t seq, size_t codec_len, uint64_t present_at = 0, uint64_t capture = 1000) {
    std::vector<uint8_t> v(28 + codec_len, 0xAB);
    memcpy(v.data(), "CMED", 4);
    v[4] = 1;
    v[5] = 28;
    for (int i = 0; i < 4; ++i) v[6 + i] = (uint8_t)(seq >> (8 * i));
    for (int i = 0; i < 8; ++i) { v[10 + i] = (uint8_t)(capture >> (8 * i)); v[18 + i] = (uint8_t)(present_at >> (8 * i)); }
    v[26] = v[27] = 0;
    return v;
}

static bool identity(const MvFrameCounters& c) {
    return c.received == c.accepted + c.dropped_malformed + c.dropped_oversize + c.dropped_out_of_order;
}

static void test_python_frames() {
    int ok = 0, bad = 0;
    for (int i = 0; i < kMvFrameCaseCount; ++i) {
        const MvFrameCase& c = kMvFrameCases[i];
        const uint8_t* p = (const uint8_t*)c.bytes;
        MvFrameHeader h;
        const uint8_t* codec = nullptr;
        size_t clen = 0;
        const MvFrameVerdict v = mv_frame_decode(p, c.len, 0, &h, &codec, &clen);
        if (!c.ok) {
            ++bad;
            if (v != MvFrameVerdict::Malformed) { printf("frame %d should be malformed\n", i); CHECK(false); }
            continue;
        }
        ++ok;
        const bool same = v == MvFrameVerdict::Ok && h.version == 1 && h.header_length == c.header_length && h.sequence == c.sequence &&
                          h.capture_ms == c.capture_ms && h.present_at_ms == c.present_at_ms && h.flags == c.flags &&
                          clen == c.codec_len && codec == p + c.header_length;
        if (!same) printf("frame %d read otherwise than Python reads it\n", i);
        CHECK(same);
        /* head first: the same answer from the first 28 bytes and the length of the whole */
        MvFrameHeader h2;
        size_t off = 0;
        CHECK(mv_frame_decode_head(p, 28, c.len, 0, &h2, &off) == MvFrameVerdict::Ok && off == c.header_length && h2.sequence == c.sequence);
        CHECK(mv_frame_decode_head(p, 28, c.len, c.codec_len, &h2, &off) == MvFrameVerdict::Ok);
        if (c.codec_len > 1) CHECK(mv_frame_decode_head(p, 28, c.len, c.codec_len - 1, &h2, &off) == MvFrameVerdict::Oversize);
        MvFrameReceiver r(c.codec_len);
        CHECK(r.receive(p, c.len, nullptr, nullptr, nullptr) == MvFrameVerdict::Ok && r.counters().accepted == 1);
    }
    CHECK(ok >= 12 && bad >= 12);
    /* the two headers of the spec (the first two cases) */
    const MvFrameCase& g1 = kMvFrameCases[0];
    const MvFrameCase& g2 = kMvFrameCases[1];
    CHECK(g1.sequence == 1 && g1.capture_ms == 1798148400000ULL && g1.present_at_ms == 0 && g1.len == 32);
    CHECK(g2.sequence == 4294967295u && g2.capture_ms == 1798148400040ULL && g2.present_at_ms == 1798148400500ULL);
    for (int i = 0; i < kMvSeqPairCount; ++i) {
        MvFrameOrder o;
        o.accept(kMvSeqPairs[i].last);
        if (o.newer(kMvSeqPairs[i].sequence) != (kMvSeqPairs[i].newer != 0)) printf("pair %d: %u after %u\n", i, kMvSeqPairs[i].sequence, kMvSeqPairs[i].last);
        CHECK(o.newer(kMvSeqPairs[i].sequence) == (kMvSeqPairs[i].newer != 0));
        MvFrameOrder fresh;
        CHECK(fresh.newer(kMvSeqPairs[i].sequence));                              /* the first frame is always newer */
    }
}

static void test_rules_in_order() {
    MvFrameHeader h;
    const uint8_t* codec;
    size_t n;
    std::vector<uint8_t> f = frame(1, 10);
    CHECK(mv_frame_decode(f.data(), f.size(), 10, &h, &codec, &n) == MvFrameVerdict::Ok && n == 10);
    CHECK(mv_frame_decode(f.data(), f.size(), 9, &h, &codec, &n) == MvFrameVerdict::Oversize);             /* max + 1 */
    CHECK(mv_frame_decode(f.data(), f.size(), 0, &h, &codec, &n) == MvFrameVerdict::Ok);                   /* 0: no limit */
    CHECK(mv_frame_decode(nullptr, 40, 0, &h, &codec, &n) == MvFrameVerdict::Malformed);
    f[5] = 29;                                                                                             /* header_length 29: one byte is skipped */
    CHECK(mv_frame_decode(f.data(), f.size(), 0, &h, &codec, &n) == MvFrameVerdict::Ok && n == 9 && codec == f.data() + 29);
    f[5] = (uint8_t)f.size();
    CHECK(mv_frame_decode(f.data(), f.size(), 0, &h, &codec, &n) == MvFrameVerdict::Malformed);            /* no codec bytes */
    /* malformed comes before oversize */
    std::vector<uint8_t> big = frame(1, 100);
    big[0] = 'X';
    CHECK(mv_frame_decode(big.data(), big.size(), 10, &h, &codec, &n) == MvFrameVerdict::Malformed);
    /* head: a message shorter than a header is malformed whatever has arrived of it */
    CHECK(mv_frame_decode_head(f.data(), 27, 27, 0, &h, nullptr) == MvFrameVerdict::Malformed);
    CHECK(mv_frame_decode_head(f.data(), 28, 28, 0, &h, nullptr) == MvFrameVerdict::Malformed);
}

static void test_receiver_counters() {
    MvFrameReceiver r(100);
    MvFrameHeader h;
    const uint8_t* codec;
    size_t n;
    auto feed = [&](const std::vector<uint8_t>& f) { return r.receive(f.data(), f.size(), &h, &codec, &n); };
    /* serial arithmetic across the wrap: 4294967294, 4294967295, 0 are accepted in turn */
    CHECK(feed(frame(4294967294u, 4)) == MvFrameVerdict::Ok && identity(r.counters()));
    CHECK(feed(frame(4294967295u, 4)) == MvFrameVerdict::Ok && identity(r.counters()));
    CHECK(feed(frame(0, 4)) == MvFrameVerdict::Ok && identity(r.counters()));
    CHECK(feed(frame(10, 4)) == MvFrameVerdict::Ok);
    CHECK(feed(frame(9, 4)) == MvFrameVerdict::OutOfOrder && identity(r.counters()));                      /* 9 after 10 */
    CHECK(feed(frame(10, 4)) == MvFrameVerdict::OutOfOrder);                                               /* the same sequence */
    CHECK(feed(frame(11, 101)) == MvFrameVerdict::Oversize && identity(r.counters()));
    std::vector<uint8_t> bad = frame(12, 4);
    bad[4] = 2;
    CHECK(feed(bad) == MvFrameVerdict::Malformed && identity(r.counters()));
    CHECK(feed(frame(11, 100)) == MvFrameVerdict::Ok && identity(r.counters()));                           /* oversize and malformed did not move the order */
    MvFrameCounters c = r.counters();
    CHECK(c.received == 9 && c.accepted == 5 && c.dropped_out_of_order == 2 && c.dropped_oversize == 1 && c.dropped_malformed == 1);
    CHECK(c.present_at_degraded == 0);
    /* a stall: the first frame after it is accepted whatever its sequence; a fresh receiver too */
    CHECK(feed(frame(3, 4)) == MvFrameVerdict::OutOfOrder);
    r.reset_order();
    CHECK(feed(frame(3, 4)) == MvFrameVerdict::Ok && identity(r.counters()));
    MvFrameReceiver fresh(100);
    CHECK(fresh.receive(frame(0, 4).data(), 32, nullptr, nullptr, nullptr) == MvFrameVerdict::Ok);
    /* present_at is counted when it is not 0, and the frame is accepted all the same */
    CHECK(feed(frame(4, 4, 1798148400500ULL)) == MvFrameVerdict::Ok && r.counters().present_at_degraded == 1 && identity(r.counters()));
    /* head first: a frame is counted when it is decided, a half-way frame is counted nowhere yet */
    const std::vector<uint8_t> f = frame(5, 20);
    size_t off;
    CHECK(r.head(f.data(), 28, f.size(), &h, &off) == MvFrameVerdict::Ok && off == 28 && identity(r.counters()));
    const uint32_t before = r.counters().received;
    CHECK(before == r.counters().accepted + r.counters().dropped_malformed + r.counters().dropped_oversize + r.counters().dropped_out_of_order);
    r.broken();                                                                                            /* it did not arrive whole */
    CHECK(r.counters().received == before + 1 && r.counters().dropped_malformed == c.dropped_malformed + 1 && identity(r.counters()));
    CHECK(r.head(f.data(), 28, f.size(), &h, &off) == MvFrameVerdict::Ok);                                 /* the order did not move: 5 is still newer */
    r.complete(h);
    CHECK(identity(r.counters()) && r.head(f.data(), 28, f.size(), &h, &off) == MvFrameVerdict::OutOfOrder);
}

int main() {
    test_python_frames();
    test_rules_in_order();
    test_receiver_counters();
    printf(fails ? "mv_frame: %d FAILED\n" : "mv_frame: all passed\n", fails);
    return fails ? 1 : 0;
}
