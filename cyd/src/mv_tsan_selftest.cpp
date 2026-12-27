/* The two tasks of the camera picture logic, run as two threads under the thread sanitizer (env native_mv_tsan).
 * The source's task writes pictures and switches streams (MvIntake::drop_all); the draw task adopts, holds the bytes
 * that current() gave it and reads them again and again.  What must hold:
 *   - the bytes a user holds never change (the sanitizer reports a write to them as a data race, the test as a changed byte);
 *   - after a switch, the user's next call gets nothing or a picture of a later stream, never one of the old streams;
 *   - the description keeper and its counters are read from another task while the bus task writes them.
 * Exit 0 = all pass; the sanitizer itself stops the program with exit 66 on a race. */
#include "mv_core.h"

#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

static std::atomic<int> g_fails{0};
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++g_fails; } } while (0)

static std::mutex g_mu;
static void lk(void*) { g_mu.lock(); }
static void ul(void*) { g_mu.unlock(); }

static constexpr size_t kPic = 512;
static constexpr unsigned kPerStream = 3;

static uint8_t byte_of(uint32_t stream, uint32_t seq, size_t i) { return (uint8_t)(stream * 131u + seq * 17u + (uint32_t)i * 7u); }

static void fill(uint8_t* b, uint32_t stream, uint32_t seq) {
    memcpy(b, &stream, 4);
    memcpy(b + 4, &seq, 4);
    for (size_t i = 8; i < kPic; ++i) b[i] = byte_of(stream, seq, i);
}

/* the picture at p is whole and of the stream it says it is */
static bool whole(const uint8_t* p, uint32_t* stream) {
    uint32_t s, q;
    memcpy(&s, p, 4);
    memcpy(&q, p + 4, 4);
    *stream = s;
    for (size_t i = 8; i < kPic; ++i)
        if (p[i] != byte_of(s, q, i)) return false;
    return true;
}

static void pictures(int nbuf, unsigned streams) {
    std::vector<uint8_t> b0(kPic), b1(kPic), b2(kPic);
    MvLockOps ops = {lk, ul, nullptr};
    MvSlots slots(b0.data(), b1.data(), nbuf == 3 ? b2.data() : nullptr, kPic, &ops);
    MvIntake in(&slots, nullptr, nullptr);
    std::atomic<uint32_t> dropped{0};               /* streams up to this one were dropped (the drop was asked and returned) */
    std::atomic<bool> done{false};
    std::atomic<unsigned long> seen{0}, nothing{0}, changed{0}, old_shown{0};

    std::thread source([&] {
        MvFrameInfo info;
        uint32_t seq = 0;
        for (uint32_t stream = 1; stream <= streams; ++stream) {
            for (unsigned k = 0; k < kPerStream; ++k) {
                size_t cap = 0;
                uint8_t* w = in.begin(&cap);
                fill(w, stream, ++seq);
                in.end(info, kPic, true);
            }
            in.drop_all();                          /* the stream ends: the source's task asks, it frees nothing in use */
            dropped.store(stream, std::memory_order_release);
        }
        done.store(true);
    });
    std::thread user([&] {
        unsigned long n = 0;
        while (!done.load()) {
            const uint32_t d = dropped.load(std::memory_order_acquire);
            const int how = (int)(n++ % 4);
            if (how == 1) slots.adopt();
            else if (how == 2) { struct R { static bool yes(void*, const uint8_t*, size_t) { return true; } }; slots.adopt_checked(R::yes, nullptr); }
            size_t len = 0;
            const uint8_t* p = slots.current(&len);
            if (!p) { ++nothing; continue; }
            uint32_t stream = 0;
            if (!whole(p, &stream)) { ++changed; continue; }
            if (stream <= d) ++old_shown;           /* a picture of a stream dropped before this call */
            ++seen;
            for (int again = 0; again < 20; ++again) {   /* hold it: the writer is busy meanwhile */
                std::this_thread::yield();
                uint32_t s2 = 0;
                if (!whole(p, &s2) || s2 != stream) { ++changed; break; }
            }
            if (how == 3) { (void)slots.ready(); (void)slots.stats(); (void)slots.current_info(nullptr); }
        }
    });
    source.join();
    user.join();
    printf("pictures, %d buffers: %u streams, user saw %lu pictures and %lu times nothing; changed %lu, old shown %lu\n", nbuf, streams,
           seen.load(), nothing.load(), changed.load(), old_shown.load());
    CHECK(changed.load() == 0 && old_shown.load() == 0 && seen.load() > 0);
}

static void keeper() {
    MvLockOps ops = {lk, ul, nullptr};
    const MvEnvelope env = {1024, 1024, 0, true, false};
    MvDescKeeper k(env, &ops);
    char host[32];
    snprintf(host, sizeof host, "%d.%d.%d.%d", 192, 168, 7, 20);       /* an address of the home ranges, built from parts */
    std::string good[2];
    for (int i = 0; i < 2; ++i)
        good[i] = std::string("{\"schema\":\"composeio.media/1\",\"live\":true,\"variants\":[{\"id\":\"") + (i ? "b" : "a") +
                  "\",\"codec\":\"jpeg\",\"width\":320,\"height\":240,\"max_fps\":10,\"max_frame_bytes\":40000,\"transport\":{\"kind\":\"http-mjpeg\","
                  "\"url\":\"http://" + host + ":8090/f.mjpeg\"}}],\"updated_at\":1.0}";
    std::atomic<bool> done{false};
    std::thread bus([&] {
        for (int r = 0; r < 20000; ++r) {
            k.on_bus(good[r % 2].c_str());
            if (r % 5 == 0) k.on_bus("not json");
            if (r % 7 == 0) k.on_bus("{}");
        }
        done.store(true);
    });
    std::thread other([&] {
        uint32_t last_bad = 0, last_changes = 0;
        while (!done.load()) {
            MvDescriptor d;
            uint32_t gen;
            (void)k.snapshot(d, gen);
            (void)k.present(); (void)k.supported(); (void)k.running(); (void)k.generation();
            const uint32_t b = k.bad_count(), c = k.changes();
            const bool spoke = k.bus_has_spoken();            /* read last: a count above 0 means the bus has spoken */
            CHECK(b >= last_bad && c >= last_changes && (spoke || (b == 0 && c == 0)));
            last_bad = b; last_changes = c;
        }
    });
    bus.join();
    other.join();
    printf("keeper: %u bad texts, %u changes\n", k.bad_count(), k.changes());
}

int main(int argc, char** argv) {
    const unsigned streams = argc > 1 ? (unsigned)atoi(argv[1]) : 20000;
    pictures(2, streams);
    pictures(3, streams);
    keeper();
    printf(g_fails.load() ? "mv_tsan: %d FAILED\n" : "mv_tsan: all passed\n", g_fails.load());
    return g_fails.load() ? 1 : 0;
}
