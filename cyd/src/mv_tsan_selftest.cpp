/* The two tasks of the camera picture logic, run as two threads under the thread sanitizer (env native_mv_tsan).
 * The source's task writes pictures and switches streams (MvIntake::drop_all); the draw task adopts, holds the bytes
 * that current() gave it and reads them again and again.  What must hold:
 *   - the bytes a user holds never change (the sanitizer reports a write to them as a data race, the test as a changed byte);
 *   - after a switch, the user's next call gets nothing or a picture of a later stream, never one of the old streams;
 *   - the description keeper and its counters are read from another task while the bus task writes them;
 *   - the lane source's counters (stats, frames) and its stop flag are used by other tasks while the source's task runs.
 * Exit 0 = all pass; the sanitizer itself stops the program with exit 66 on a race. */
#include "mv_core.h"
#include "mv_source.h"

#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <string>
#include <thread>
#include <vector>
#include <cstdint>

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

/* ---- the lane source: its task runs run(); another task stops it and reads its counters ---- */
static std::vector<uint8_t> lane_frame(uint32_t seq, bool broken) {
    std::vector<uint8_t> v(28 + 100, 0x55);
    memcpy(v.data(), broken ? "XMED" : "CMED", 4);
    v[4] = 1;
    v[5] = 28;
    for (int i = 0; i < 4; ++i) v[6 + i] = (uint8_t)(seq >> (8 * i));
    const uint64_t ms = 1798148400000ULL + seq;
    for (int i = 0; i < 8; ++i) { v[10 + i] = (uint8_t)(ms >> (8 * i)); v[18 + i] = 0; }
    v[28] = 0xFF; v[29] = 0xD8; v[126] = 0xFF; v[127] = 0xD9;
    return v;
}

struct LaneRig : MvLaneTransport {
    std::atomic<unsigned> sent{0};
    std::atomic<unsigned> goal{0};
    uint32_t clock = 1000;                                 /* the source's task only */
    bool open(const char*, const char*) override { return true; }
    bool pump(MvLaneSource& sink, uint32_t) override {
        const unsigned n = ++sent;
        const std::vector<uint8_t> m = lane_frame(n, n % 5 == 0);
        const size_t cut = 40 + n % 50;                   /* two fragments */
        sink.on_data(m.data(), cut, 0, m.size());
        sink.on_data(m.data() + cut, m.size() - cut, cut, m.size());
        std::this_thread::yield();
        return n % 50 != 0;                               /* now and then the connection ends: the source reconnects */
    }
    void close() override {}
    static uint32_t now_ms(void* u) { return ((LaneRig*)u)->clock += 3; }
    static bool link_up(void*) { return true; }
    static void sleep_ms(void*, uint32_t) { std::this_thread::yield(); }
};

static std::mutex g_lane_mu;                           /* the lane source's own lock: nothing else orders it with the other task */
static void lane_lk(void*) { g_lane_mu.lock(); }
static void lane_ul(void*) { g_lane_mu.unlock(); }

static void lane(unsigned frames) {
    MvLockOps ops = {lk, ul, nullptr};
    MvLockOps lane_ops = {lane_lk, lane_ul, nullptr};
    const MvEnvelope env = {1280, 720, 0, true, true};
    std::vector<uint8_t> b0(4096), b1(4096), b2(4096);
    MvSlots slots(b0.data(), b1.data(), b2.data(), 4096, &ops);
    MvIntake in(&slots, nullptr, nullptr);
    MvDescKeeper keeper(env, &ops);
    keeper.on_bus("{\"schema\":\"composeio.media/1\",\"live\":true,\"variants\":[{\"id\":\"v640\",\"codec\":\"jpeg\",\"width\":640,"
                  "\"height\":480,\"max_fps\":30,\"max_frame_bytes\":4000,\"transport\":{\"kind\":\"bus\",\"lane\":\"camera\"}}],"
                  "\"updated_at\":1798148400.0}");
    LaneRig rig;
    rig.goal = frames;
    MvSourceHost host = {LaneRig::now_ms, LaneRig::link_up, LaneRig::sleep_ms, nullptr, &rig};
    MvLaneSource src(&keeper, &in, &rig, host, MvLaneSource::kNoSignalAfterMs, &lane_ops);
    std::atomic<bool> done{false};
    std::atomic<unsigned long> reads{0};
    std::thread source([&] { src.run(); done.store(true); });
    std::thread other([&] {
        uint32_t last_received = 0, last_connects = 0;
        const auto start = std::chrono::steady_clock::now();
        bool timed_out = false;
        while (!done.load()) {
            if (!timed_out && std::chrono::steady_clock::now() - start > std::chrono::seconds(60)) {   /* a source that never runs: end the test, red */
                timed_out = true;
                CHECK(!"the lane source did not run: no frame in 60 seconds");
                src.stop();
            }
            MvSourceStats s;
            MvFrameCounters f;
            MvFrameCounters g;
            MvSourceStats t;
            for (int again = 0; again < 16; ++again) { g = src.frames(); t = src.stats(); }   /* back to back: nothing of ours between them */
            src.snapshot(s, f);
            CHECK(f.received == f.accepted + f.dropped_malformed + f.dropped_oversize + f.dropped_out_of_order);
            CHECK(f.received >= last_received && s.connects >= last_connects && f.received >= g.received && s.connects >= t.connects);
            last_received = f.received; last_connects = s.connects;
            ++reads;
            if (f.received >= rig.goal.load()) src.stop();     /* another task stops it, while the source's task reads the flag */
        }
    });
    source.join();
    other.join();
    const MvFrameCounters f = src.frames();
    printf("lane source: %u frames sent, received %u accepted %u malformed %u; other task read the counters %lu times\n", rig.sent.load(),
           f.received, f.accepted, f.dropped_malformed, reads.load());
    CHECK(f.received == rig.sent.load() && f.accepted + f.dropped_malformed == f.received && f.accepted > 0 && f.dropped_malformed > 0);
    const MvSourceStats s = src.stats();
    CHECK(s.connects >= 1 && (s.connects == s.ended || s.connects == s.ended + 1));
}

/* stop() from another task that lands before the source's task enters run() is kept: run() returns, whichever of the two goes first.
 * (A run() that cleared the flag at its start would loop until a second stop().)  Each round is a new source; the two tasks start
 * together.  A source that does not return within 2 seconds is stopped by the test, and the round fails. */
static void stop_before_run(unsigned rounds) {
    const MvEnvelope env = {1280, 720, 0, true, true};
    unsigned late = 0;
    for (unsigned round = 0; round < rounds; ++round) {
        std::vector<uint8_t> b0(256), b1(256);
        MvLockOps ops = {lk, ul, nullptr};
        MvSlots slots(b0.data(), b1.data(), nullptr, 256, &ops);
        MvIntake in(&slots, nullptr, nullptr);
        MvDescKeeper keeper(env, &ops);                  /* no description: run() has nothing to do but wait for a stop */
        LaneRig rig;
        MvSourceHost host = {LaneRig::now_ms, LaneRig::link_up, LaneRig::sleep_ms, nullptr, &rig};
        MvLaneSource src(&keeper, &in, &rig, host);
        std::atomic<bool> go{false}, done{false};
        const bool stop_first = round % 2 == 0;          /* half the rounds: the stopping task has had a head start */
        std::thread stopper([&] {
            while (!go.load()) std::this_thread::yield();
            src.stop();
        });
        std::thread source([&] {
            while (!go.load()) std::this_thread::yield();
            if (stop_first) std::this_thread::sleep_for(std::chrono::microseconds(200));
            src.run();
            done.store(true);
        });
        go.store(true);
        stopper.join();
        const auto start = std::chrono::steady_clock::now();
        while (!done.load() && std::chrono::steady_clock::now() - start < std::chrono::seconds(2)) std::this_thread::sleep_for(std::chrono::milliseconds(1));
        if (!done.load()) { ++late; src.stop(); }
        source.join();
    }
    CHECK(late == 0);
    printf("stop before run: %u rounds, %u sources that kept running after a stop() sent before run()\n", rounds, late);
}

int main(int argc, char** argv) {
    const unsigned streams = argc > 1 ? (unsigned)atoi(argv[1]) : 20000;
    pictures(2, streams);
    pictures(3, streams);
    keeper();
    lane(streams);
    stop_before_run(100);
    printf(g_fails.load() ? "mv_tsan: %d FAILED\n" : "mv_tsan: all passed\n", g_fails.load());
    return g_fails.load() ? 1 : 0;
}
