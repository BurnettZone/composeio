/* Host test of the bus-lane source of the camera display (env native_mv_lane).  Exit 0 = all pass.
 * A fake transport stands behind MvLaneTransport; there is no chip transport and no demand record yet.
 * test/mv_frame_golden_generated.h holds the two golden frames of spec 108 and frames as Python writes them. */
#include "mv_source.h"
#include "mv_split.h"

#include "../test/mv_frame_golden_generated.h"

#include <cmath>
#include <cstdio>
#include <cstring>
#include <functional>
#include <string>
#include <vector>
#include <cstdint>

static int fails = 0;
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++fails; } } while (0)

static const MvEnvelope kEnv = {1280, 720, 0, true, true};

static std::string bus_description(unsigned max_frame_bytes, const char* lane = "camera", const char* variant = "v640", const char* live = "true") {
    char b[512];
    snprintf(b, sizeof b,
             "{\"schema\":\"composeio.media/1\",\"live\":%s,\"variants\":[{\"id\":\"%s\",\"codec\":\"jpeg\",\"width\":640,\"height\":480,\"max_fps\":30,"
             "\"max_frame_bytes\":%u,\"transport\":{\"kind\":\"bus\",\"lane\":\"%s\"}}],\"updated_at\":1798148400.0}", live, variant, max_frame_bytes, lane);
    return b;
}
static std::string http_description() {
    return "{\"schema\":\"composeio.media/1\",\"live\":true,\"variants\":[{\"id\":\"mj\",\"codec\":\"jpeg\",\"width\":640,\"height\":480,\"max_fps\":30,"
           "\"max_frame_bytes\":60000,\"transport\":{\"kind\":\"http-mjpeg\",\"url\":\"http://cam.local:8080/s.mjpg\"}}],\"updated_at\":1798148400.0}";
}

/* a JPEG of n bytes: SOI, filler, EOI */
static std::vector<uint8_t> jpeg(size_t n, unsigned seed = 1) {
    std::vector<uint8_t> v(n);
    v[0] = 0xFF; v[1] = 0xD8; v[n - 2] = 0xFF; v[n - 1] = 0xD9;
    for (size_t i = 2; i + 2 < n; ++i) v[i] = (uint8_t)((i * 13 + seed * 7) & 0x7F);
    return v;
}

static std::vector<uint8_t> frame(uint32_t seq, const std::vector<uint8_t>& data, uint64_t capture_ms = 1798148400000ULL, uint64_t present_at = 0, unsigned hl = 28) {
    std::vector<uint8_t> v(hl, 0);
    memcpy(v.data(), "CMED", 4);
    v[4] = 1;
    v[5] = (uint8_t)hl;
    for (int i = 0; i < 4; ++i) v[6 + i] = (uint8_t)(seq >> (8 * i));
    for (int i = 0; i < 8; ++i) { v[10 + i] = (uint8_t)(capture_ms >> (8 * i)); v[18 + i] = (uint8_t)(present_at >> (8 * i)); }
    v.insert(v.end(), data.begin(), data.end());
    return v;
}

/* ---- the fake host and transport ---- */
struct FakeHost {
    uint32_t now = 1000;
    bool link = true;
    int sleeps = 0, sleep_limit = 100000;
    std::vector<uint32_t> slept;
    int beats = 0;
    int link_blips = 0;                    /* the next link_up() calls that answer false, one each, before the link is up again */
    MvLaneSource* src = nullptr;
    std::function<void(int)> on_sleep;     /* called after each sleep with the number of sleeps so far */
    std::function<void()> on_beat;         /* called at each beat of the task */
    static uint32_t now_ms(void* u) { return ((FakeHost*)u)->now; }
    static bool link_up(void* u) {
        FakeHost* h = (FakeHost*)u;
        if (h->link_blips > 0) { --h->link_blips; return false; }
        return h->link;
    }
    static void sleep_ms(void* u, uint32_t ms) {
        FakeHost* h = (FakeHost*)u;
        h->now += ms;
        h->slept.push_back(ms);
        if (h->on_sleep) h->on_sleep(h->sleeps + 1);
        if (++h->sleeps >= h->sleep_limit && h->src) h->src->stop();
    }
    static void beat(void* u) { FakeHost* h = (FakeHost*)u; ++h->beats; if (h->on_beat) h->on_beat(); }
    MvSourceHost host() { return {now_ms, link_up, sleep_ms, beat, this}; }
};

struct FakeTransport : MvLaneTransport {
    int open_ok_after = 0;                 /* the first n opens fail */
    int fail_open = 0;                     /* the open with this number (1 is the first) fails, the others do not */
    std::function<void()> on_open;         /* called at the start of every open */
    int opens = 0, closes = 0;
    std::string lane, variant;
    std::vector<std::string> variants;
    std::vector<std::function<bool(MvLaneSource&)>> steps;
    size_t next = 0;
    MvLaneSource* src = nullptr;
    FakeHost* fh = nullptr;
    std::vector<uint32_t> open_times;
    bool open(const char* l, const char* v) override {
        open_times.push_back(fh ? fh->now : 0); ++opens; lane = l; variant = v; variants.push_back(v);
        if (on_open) on_open();
        return opens > open_ok_after && opens != fail_open;
    }
    bool pump(MvLaneSource& sink, uint32_t) override {
        if (next >= steps.size()) { sink.stop(); return true; }
        return steps[next++](sink);
    }
    void close() override { ++closes; }
};

/* send a message in fragments of `frag` bytes */
static void send(MvLaneSource& s, const std::vector<uint8_t>& m, size_t frag) {
    size_t off = 0;
    do {
        const size_t n = frag < m.size() - off ? frag : m.size() - off;
        s.on_data(m.data() + off, n, off, m.size());
        off += n;
    } while (off < m.size());
}

struct Rig {
    std::vector<uint8_t> b0, b1, b2;
    MvSlots slots;
    MvIntake in;
    MvDescKeeper keeper;
    FakeHost fh;
    FakeTransport tr;
    MvLaneSource src;
    explicit Rig(size_t cap = 4096, bool three = true)
        : b0(cap), b1(cap), b2(cap), slots(b0.data(), b1.data(), three ? b2.data() : nullptr, cap), in(&slots, nullptr, nullptr), keeper(kEnv),
          src(&keeper, &in, &tr, fh.host()) {
        fh.src = &src;
        tr.src = &src;
        tr.fh = &fh;
    }
    MvDescriptor attach(unsigned max_frame_bytes) {
        MvDescriptor d;
        const std::string t = bus_description(max_frame_bytes);
        CHECK(mv_desc_parse(t.c_str(), t.size(), kEnv, d) == MvDescStatus::Ok);
        src.attach(d, fh.now);
        return d;
    }
    /* the identity of the spec, after every step */
    bool identity() const {
        const MvFrameCounters& c = src.frames();
        const MvSlotStats s = slots.stats();
        return c.received == c.accepted + c.dropped_malformed + c.dropped_oversize + c.dropped_out_of_order &&
               c.accepted == s.adopted + s.replaced + s.rejected + (slots.ready() ? 1u : 0u) && s.written == c.accepted;
    }
};

static void test_golden_frames() {
    for (size_t frag : {(size_t)1, (size_t)5, (size_t)27, (size_t)28, (size_t)29, (size_t)30, (size_t)1500, (size_t)100000}) {
        for (int g = 0; g < 2; ++g) {
            Rig r;
            r.attach(100);
            const MvFrameCase& c = kMvFrameCases[g];
            const std::vector<uint8_t> m((const uint8_t*)c.bytes, (const uint8_t*)c.bytes + c.len);
            send(r.src, m, frag);
            CHECK(r.identity() && r.src.frames().accepted == 1 && r.src.frames().received == 1 && r.slots.ready());
            CHECK(r.src.frames().present_at_degraded == (g == 1 ? 1u : 0u));
            { MvSourceStats ss; MvFrameCounters ff; r.src.snapshot(ss, ff);   /* the published copy is the whole, as of the call's end */
              CHECK(ff.accepted == 1 && ff.received == 1 && ss.out_of_place == 0 && r.src.stats().connects == ss.connects); }
            CHECK(r.slots.adopt());
            size_t len = 0;
            const uint8_t* got = r.slots.current(&len);
            const uint8_t ff[4] = {0xFF, 0xD8, 0xFF, 0xD9};
            CHECK(len == 4 && !memcmp(got, ff, 4));
            MvFrameInfo info;
            CHECK(r.slots.current_info(&info) && info.sequence == (int64_t)c.sequence && info.capture_time == (double)c.capture_ms / 1000.0);
            if (g == 0) CHECK(info.sequence == 1 && info.capture_time == 1798148400.000);
            if (g == 1) CHECK(info.sequence == 4294967295LL && info.sequence > 0 && info.capture_time == 1798148400.040);
            CHECK(info.arrived_ms == r.fh.now);
            CHECK(r.identity());
        }
    }
    /* a first fragment shorter than the header, and fragments of every odd size across the header and the codec bytes */
    Rig r;
    r.attach(5000);
    const std::vector<uint8_t> big = frame(7, jpeg(3000));
    for (size_t frag = 1; frag < 90; frag += 3) {
        send(r.src, frame((uint32_t)(100 + frag), jpeg(3000, (unsigned)frag)), frag);
        CHECK(r.identity());
    }
    CHECK(r.src.frames().accepted == 30 && r.src.frames().received == 30 && r.slots.stats().replaced == 29);
    /* the frames Python writes, read whole and in pieces of 7 */
    for (int i = 0; i < kMvFrameCaseCount; ++i) {
        const MvFrameCase& c = kMvFrameCases[i];
        Rig q;
        q.attach(200000);
        const std::vector<uint8_t> m((const uint8_t*)c.bytes, (const uint8_t*)c.bytes + c.len);
        if (c.ok) {   /* the codec bytes of these frames are not all JPEGs: only those that are come out as pictures */
            send(q.src, m, 7);
            const bool jpeg_ok = c.codec_len >= 4 && m[c.header_length] == 0xFF && m[c.header_length + 1] == 0xD8 &&
                                 m[c.len - 2] == 0xFF && m[c.len - 1] == 0xD9;
            CHECK(q.identity() && q.src.frames().received == 1 && q.src.frames().accepted == (jpeg_ok ? 1u : 0u));
        } else {
            send(q.src, m, 7);
            CHECK(q.identity() && q.src.frames().dropped_malformed == 1 && q.src.frames().received == 1 && !q.slots.ready());
        }
    }
}

static void test_rules() {
    Rig r(4096);
    r.attach(100);
    auto step = [&](const std::vector<uint8_t>& m, size_t frag) { send(r.src, m, frag); CHECK(r.identity()); return r.src.frames(); };
    const std::vector<uint8_t> pic = jpeg(60);
    /* malformed: bad magic, version 2, header_length 27, header_length over the payload, no codec bytes */
    std::vector<uint8_t> m = frame(1, pic);
    m[0] = 'X';
    CHECK(step(m, 28).dropped_malformed == 1);
    m = frame(1, pic); m[4] = 2;
    CHECK(step(m, 11).dropped_malformed == 2);
    m = frame(1, pic); m[5] = 27;
    CHECK(step(m, 1000).dropped_malformed == 3);
    m = frame(1, pic); m[5] = (uint8_t)(m.size() + 1);
    CHECK(step(m, 33).dropped_malformed == 4);
    m = frame(1, pic); m[5] = (uint8_t)m.size();
    CHECK(step(m, 1).dropped_malformed == 5);
    const std::vector<uint8_t> whole = frame(1, pic);
    CHECK(step(std::vector<uint8_t>(whole.begin(), whole.begin() + 27), 4).dropped_malformed == 6);   /* 27 bytes: shorter than a header */
    CHECK(step(std::vector<uint8_t>(), 4).dropped_malformed == 7);                                    /* nothing */
    CHECK(r.src.frames().accepted == 0 && !r.slots.ready());
    /* oversize: at max (100) accepted, at max + 1 dropped, and before a byte of the picture is stored */
    const uint32_t oversize_before = r.src.frames().dropped_oversize;
    CHECK(step(frame(1, jpeg(101)), 40).dropped_oversize == oversize_before + 1 && !r.slots.ready() && r.slots.stats().aborted == 0);
    CHECK(step(frame(1, jpeg(100)), 40).accepted == 1);
    CHECK(r.slots.adopt());
    /* sequences across the wrap, on a source that has seen nothing */
    Rig w(4096);
    w.attach(100);
    auto wstep = [&](const std::vector<uint8_t>& m) { send(w.src, m, 9); CHECK(w.identity()); return w.src.frames(); };
    CHECK(wstep(frame(4294967294u, jpeg(10))).accepted == 1);
    CHECK(wstep(frame(4294967295u, jpeg(10))).accepted == 2);
    CHECK(wstep(frame(0, jpeg(10))).accepted == 3);
    CHECK(wstep(frame(10, jpeg(10))).accepted == 4);
    CHECK(wstep(frame(9, jpeg(10))).dropped_out_of_order == 1);                         /* 9 after 10 */
    CHECK(wstep(frame(10, jpeg(10))).dropped_out_of_order == 2);
    CHECK(w.src.frames().accepted == 4);
    /* a stall: after no_signal_after_ms the order memory is reset, once, and a lower sequence is accepted */
    w.fh.now += 1999;
    w.src.tick(w.fh.now);
    CHECK(w.src.stats().stalls == 0);
    CHECK(wstep(frame(3, jpeg(10))).dropped_out_of_order == 3);
    w.fh.now += 1;
    w.src.tick(w.fh.now);
    w.src.tick(w.fh.now + 100);
    CHECK(w.src.stats().stalls == 1);
    CHECK(wstep(frame(3, jpeg(10))).accepted == 5);
    w.fh.now += 5000;
    w.src.tick(w.fh.now);
    CHECK(w.src.stats().stalls == 2 && wstep(frame(2, jpeg(10))).accepted == 6);
    /* a fresh source accepts 0 first, whatever came before the connection */
    Rig f;
    f.attach(100);
    CHECK((send(f.src, frame(0, jpeg(10)), 9), f.src.frames().accepted == 1) && f.identity());
    /* the connection ends: the next frame is always newer */
    f.src.end_of_connection();
    CHECK((send(f.src, frame(0, jpeg(10)), 9), f.src.frames().accepted == 2) && f.identity());
    /* not a picture: counted as malformed, never accepted */
    std::vector<uint8_t> text(40, 'a');
    CHECK((send(f.src, frame(5, text), 9), f.src.frames().accepted == 2 && f.src.frames().dropped_malformed == 1) && f.identity());
    CHECK(f.in.refused() == 1 && f.slots.ready());                                       /* the one before is still waiting */
}

static void test_newest_wins_and_cuts() {
    Rig r;
    r.attach(1000);
    const std::vector<uint8_t> a = jpeg(300, 1), b = jpeg(300, 2), c = jpeg(300, 3), d = jpeg(300, 4);
    send(r.src, frame(1, a), 50);
    CHECK(r.slots.adopt());                                                             /* the decoder holds frame 1 */
    send(r.src, frame(2, b), 50);
    send(r.src, frame(3, c), 50);
    send(r.src, frame(4, d), 50);
    CHECK(r.slots.stats().replaced == 2 && r.identity() && r.src.frames().accepted == 4);
    size_t len = 0;
    CHECK(!memcmp(r.slots.current(&len), a.data(), a.size()));                          /* the one in use is whole and unchanged */
    CHECK(r.slots.adopt() && !memcmp(r.slots.current(&len), d.data(), d.size()) && len == d.size() && r.identity());   /* the newest */
    /* a frame arriving while another is half written does not tear it: the half one is dropped, the new one is whole */
    const std::vector<uint8_t> half5 = frame(5, jpeg(300, 5));
    r.src.on_data(half5.data(), 100, 0, half5.size());
    const std::vector<uint8_t> next = frame(6, jpeg(300, 6));
    send(r.src, next, 70);
    CHECK(r.src.frames().dropped_malformed == 1 && r.src.frames().accepted == 5 && r.identity());
    CHECK(r.slots.adopt() && !memcmp(r.slots.current(&len), next.data() + 28, 300));
    /* a cut: the connection ends in the middle of a picture: the previous picture stays, the half one is not shown */
    const std::vector<uint8_t> half = frame(7, jpeg(300, 5));
    r.src.on_data(half.data(), 150, 0, half.size());
    r.src.end_of_connection();
    CHECK(r.slots.stats().aborted >= 1 && !r.slots.ready() && r.identity() && r.src.frames().dropped_malformed == 2);
    CHECK(!memcmp(r.slots.current(&len), next.data() + 28, 300));
    /* the connection ends in the middle of the header, and fragments that belong to no message */
    r.src.on_data(half.data(), 10, 0, half.size());
    r.src.end_of_connection();
    CHECK(r.src.frames().dropped_malformed == 3 && r.identity());
    r.src.on_data(half.data() + 10, 50, 10, half.size());                                 /* offset 10 with no message begun */
    CHECK(r.src.stats().out_of_place == 1 && r.identity());
    r.src.on_data(half.data(), 40, 0, half.size());
    r.src.on_data(half.data() + 45, 40, 45, half.size());                                 /* a gap: the message is lost */
    CHECK(r.src.stats().out_of_place == 2 && r.src.frames().dropped_malformed == 4 && r.identity());
    r.src.on_data(half.data() + 85, 40, 85, half.size());                                 /* and the rest of it is ignored */
    CHECK(r.src.stats().out_of_place == 3 && r.src.frames().dropped_malformed == 4 && r.identity());
    r.src.on_data(half.data(), 40, 0, half.size());
    r.src.on_data(half.data() + 40, 40, 40, half.size() + 1);                             /* another total: not the same message */
    CHECK(r.src.stats().out_of_place == 4 && r.src.frames().dropped_malformed == 5 && r.identity());
    /* a message with its codec bytes cut short at the end is not a frame */
    r.src.on_data(half.data(), half.size() - 1, 0, half.size());
    r.src.end_of_connection();
    CHECK(r.identity() && r.src.frames().accepted == 5 && r.src.frames().dropped_malformed == 6);
    /* two buffers: the finished picture is overwritten the moment a new one begins */
    Rig two(1000, false);
    two.attach(1000);
    send(two.src, frame(1, a), 50);
    CHECK(two.slots.adopt());
    send(two.src, frame(2, b), 50);
    send(two.src, frame(3, c), 50);
    CHECK(two.identity() && two.slots.stats().replaced == 1 && two.slots.adopt() && !memcmp(two.slots.current(&len), c.data(), c.size()));
}

/* the HTTP path and the lane path give the same bytes in the buffers */
static void test_same_cut_as_http() {
    const std::vector<uint8_t> pic = jpeg(900, 9);
    Rig lane;
    lane.attach(2000);
    send(lane.src, frame(1, pic), 100);
    CHECK(lane.slots.adopt());
    std::vector<uint8_t> w0(2000), w1(2000), w2(2000);
    MvSlots hs(w0.data(), w1.data(), w2.data(), 2000);
    MvIntake hin(&hs, nullptr, nullptr);
    struct S {
        static uint8_t* begin(void* u, const MvPartInfo&, size_t* cap) { return ((MvIntake*)u)->begin(cap); }
        static void end(void* u, const MvPartInfo& i, size_t len, bool ok) {
            MvFrameInfo fi;
            fi.sequence = i.sequence; fi.capture_time = i.capture_time;
            ((MvIntake*)u)->end(fi, len, ok);
        }
    };
    MvSplitter sp({S::begin, S::end, &hin});
    char h[200];
    snprintf(h, sizeof h, "--b\r\nContent-Length: %zu\r\nX-Sequence: 1\r\n\r\n", pic.size());
    std::string body((const char*)pic.data(), pic.size());
    const std::string s = std::string(h) + body + "\r\n";
    sp.feed((const uint8_t*)s.data(), s.size());
    CHECK(hs.adopt());
    size_t la = 0, ha = 0;
    const uint8_t* lp = lane.slots.current(&la);
    const uint8_t* hp = hs.current(&ha);
    CHECK(la == ha && !memcmp(lp, hp, la) && !memcmp(lp, pic.data(), pic.size()));
    MvFrameInfo li, hi;
    CHECK(lane.slots.current_info(&li) && hs.current_info(&hi) && li.sequence == hi.sequence);
}

static void test_time_and_age() {
    Rig r;
    r.attach(100);
    r.fh.now = 5000;
    send(r.src, frame(4294967295u, jpeg(10), 1798148400000ULL, 1798148400500ULL), 10);
    CHECK(r.slots.adopt());
    MvFrameInfo info;
    CHECK(r.slots.current_info(&info) && info.sequence == 4294967295LL && info.capture_time == 1798148400.000);
    MvAge age;
    age.on_glass(info, 5030, 1798148400.120);                                           /* the glass is 120 ms after the capture */
    CHECK(age.stats().known == 1 && age.stats().last_ms == 120 && age.stats().lag_last_ms == 30);
    age.on_glass(info, 5040, -1.0);                                                     /* no wall clock: no age, counted */
    CHECK(age.stats().no_clock == 1 && !age.stats().last_known);
    CHECK(r.src.frames().present_at_degraded == 1);
    /* a capture time the source's clock cannot give is just a figure: 0 ms is a time, the age check judges it */
    send(r.src, frame(0, jpeg(10), 0), 10);
    CHECK(r.slots.adopt() && r.slots.current_info(&info) && info.capture_time == 0.0);
}

static void run_for(Rig& r, int sleeps) {
    r.src.rearm();                                   /* a source that was stopped runs again only after rearm() */
    r.fh.sleeps = 0;
    r.fh.sleep_limit = sleeps;
    r.src.run();
}

static void test_run_loop() {
    Rig r;
    r.tr.open_ok_after = 2;                          /* two refused connections, then it opens */
    CHECK(r.keeper.on_bus(bus_description(5000).c_str()) == MvDescEvent::Changed);
    const std::vector<uint8_t> p1 = jpeg(200, 1), p2 = jpeg(200, 2);
    r.tr.steps = {
        [&](MvLaneSource& s) { send(s, frame(1, p1), 29); return true; },
        [&](MvLaneSource& s) { send(s, frame(2, p2), 29); return true; },
        [&](MvLaneSource&) { return false; },        /* the connection drops: the order memory is reset, we reconnect */
        [&](MvLaneSource& s) { send(s, frame(1, p1), 500); return true; },               /* 1 after 2 is newer on a new connection */
    };
    run_for(r, 100000);
    CHECK(r.tr.opens == 4 && r.tr.closes == 2 && r.tr.lane == "camera" && r.tr.variant == "v640");
    /* the delays: 250 and 500 ms after two refusals, then 250 ms after the drop (the frames reset the backoff) */
    CHECK(r.tr.open_times.size() == 4 && r.tr.open_times[1] - r.tr.open_times[0] == 250 && r.tr.open_times[2] - r.tr.open_times[1] == 500 &&
          r.tr.open_times[3] - r.tr.open_times[2] == 250);
    CHECK(r.src.stats().connect_fail == 2 && r.src.stats().connects == 2 && r.src.stats().ended == 1 && r.src.stats().last_delay_ms == 250);
    CHECK(r.src.frames().accepted == 3 && r.src.frames().dropped_out_of_order == 0 && r.in.refused() == 0 && r.identity());
    CHECK(r.fh.beats > 10);                                                              /* the task's own loop beats */
    for (uint32_t ms : r.fh.slept) CHECK(ms <= 50 || ms == 20);
    /* refusals for ever: never more than 5 s apart */
    Rig f;
    f.tr.open_ok_after = 1000000;
    f.keeper.on_bus(bus_description(5000).c_str());
    std::vector<int> beats_at_sleep;
    f.fh.on_sleep = [&](int) { beats_at_sleep.push_back(f.fh.beats); };
    run_for(f, 3000);
    bool beat_between_sleeps = beats_at_sleep.size() > 100;      /* the task's heartbeat comes before every sleep of a wait, not only at the end of it */
    for (size_t i = 1; i < beats_at_sleep.size(); ++i) beat_between_sleeps = beat_between_sleeps && beats_at_sleep[i] > beats_at_sleep[i - 1];
    CHECK(beat_between_sleeps);
    uint32_t widest = 0;
    for (size_t i = 1; i < f.tr.open_times.size(); ++i) widest = f.tr.open_times[i] - f.tr.open_times[i - 1] > widest ? f.tr.open_times[i] - f.tr.open_times[i - 1] : widest;
    CHECK(f.tr.open_times.size() >= 10 && widest == 5000 && f.src.stats().last_delay_ms == 5000);
}

/* the description decides which source runs: http, bus, http again; live false; the link */
static void test_switching() {
    Rig r;
    const std::vector<uint8_t> p1 = jpeg(200, 1);
    /* an http description: this source never connects */
    CHECK(r.keeper.on_bus(http_description().c_str()) == MvDescEvent::Changed);
    run_for(r, 20);
    CHECK(r.tr.opens == 0 && r.src.stats().connects == 0);
    /* a bus description: it connects to the lane and variant, a picture comes */
    CHECK(r.keeper.on_bus(bus_description(5000).c_str()) == MvDescEvent::Changed);
    r.tr.steps = {
        [&](MvLaneSource& s) { send(s, frame(1, p1), 64); return true; },
        [&](MvLaneSource&) { CHECK(r.slots.adopt()); return true; },                       /* the decoder holds it */
        [&](MvLaneSource& s) { send(s, frame(2, p1), 64); return true; },                   /* and the next one waits */
        [&](MvLaneSource&) { CHECK(r.slots.ready() && r.slots.current(nullptr) != nullptr); r.keeper.on_bus(http_description().c_str()); return true; },
    };
    run_for(r, 20);
    CHECK(r.tr.opens == 1 && r.tr.closes == 1 && r.src.stats().switches == 1);
    /* bus -> http: no picture of the old source is shown or kept after the switch */
    CHECK(r.slots.current(nullptr) == nullptr && !r.slots.ready());
    CHECK(r.identity());
    /* http -> bus again: a new connection */
    CHECK(r.keeper.on_bus(bus_description(5000, "camera", "v640").c_str()) == MvDescEvent::Changed);
    r.tr.steps = {
        [&](MvLaneSource& s) { send(s, frame(1, p1), 64); return true; },
        [&](MvLaneSource&) { r.keeper.on_bus(bus_description(5000, "camera", "v640", "false").c_str()); return true; },   /* live false */
    };
    r.tr.next = 0;
    run_for(r, 20);
    CHECK(r.tr.opens == 2 && !r.keeper.running() && r.slots.current(nullptr) == nullptr && !r.slots.ready() && r.src.stats().switches == 2);
    /* stopped: no source runs, however long it waits */
    const int opens = r.tr.opens;
    run_for(r, 50);
    CHECK(r.tr.opens == opens);
    /* live again: it connects again, the order is new */
    CHECK(r.keeper.on_bus(bus_description(5000, "camera", "v640").c_str()) == MvDescEvent::Resumed);
    bool waiting = false;                                                                /* seen before stop() ends the run and drops it */
    r.tr.steps = {[&](MvLaneSource& s) { send(s, frame(1, p1), 64); return true; }, [&](MvLaneSource&) { waiting = r.slots.ready(); return true; }};
    r.tr.next = 0;
    run_for(r, 20);
    CHECK(r.tr.opens == opens + 1 && waiting && !r.slots.ready());
    /* another variant of the lane: the old connection is closed and a new one opened for it */
    CHECK(r.keeper.on_bus(bus_description(5000, "camera", "v320").c_str()) == MvDescEvent::Changed);
    r.tr.steps = {[&](MvLaneSource& s) { send(s, frame(1, p1), 64); return true; }, [&](MvLaneSource&) { r.keeper.on_bus(bus_description(5000, "camera", "v640").c_str()); return true; }};
    r.tr.next = 0;
    run_for(r, 20);
    CHECK(r.tr.opens == opens + 3 && r.tr.variants[r.tr.variants.size() - 2] == "v320" && r.tr.variants.back() == "v640");   /* closed, and opened again for the other */
    /* the link goes while connected: the connection is closed at once, and nothing is kept */
    CHECK(r.keeper.on_bus(bus_description(5000, "camera", "v320").c_str()) == MvDescEvent::Changed);
    r.tr.steps = {[&](MvLaneSource& s) { send(s, frame(1, p1), 64); return true; }, [&](MvLaneSource&) { r.fh.link = false; return true; }};
    r.tr.next = 0;
    const int closes = r.tr.closes;
    run_for(r, 20);
    CHECK(r.tr.closes == closes + 1 && r.slots.current(nullptr) == nullptr && !r.slots.ready());
    const int opens2 = r.tr.opens;
    run_for(r, 20);
    CHECK(r.tr.opens == opens2);                                                         /* no link: no connection */
    r.fh.link = true;
    waiting = false;
    r.tr.steps = {[&](MvLaneSource& s) { send(s, frame(1, p1), 64); return true; }, [&](MvLaneSource&) { waiting = r.slots.ready(); return true; }};
    r.tr.next = 0;
    run_for(r, 20);
    CHECK(r.tr.opens == opens2 + 1 && waiting && r.identity());
}

/* A picture is held by the draw loop while the source switches to another stream and writes three pictures of it: the
 * held bytes do not change (two buffers and three), and the draw loop's next call gets nothing or a picture of the new
 * stream, never the old one.  The source's task does the dropping here, the test's own thread stands for the draw loop. */
static void test_switch_with_a_picture_held() {
    for (int three = 0; three < 2; ++three) {
        for (int how = 0; how < 2; ++how) {          /* the next call: current() alone, or adopt() and then current() */
            Rig r(4096, three != 0);
            const std::vector<uint8_t> old_pic = jpeg(400, 1), n1 = jpeg(410, 2), n2 = jpeg(420, 3), n3 = jpeg(430, 4);
            CHECK(r.keeper.on_bus(bus_description(5000, "camera", "v320").c_str()) == MvDescEvent::Changed);
            const uint8_t* held = nullptr;
            size_t held_len = 0;
            std::vector<uint8_t> copy;
            auto unchanged = [&] { return held && !memcmp(held, copy.data(), copy.size()); };
            r.tr.steps = {
                [&](MvLaneSource& s) { send(s, frame(1, old_pic), 64); return true; },
                [&](MvLaneSource&) {                                                   /* the draw loop adopts it and holds the bytes */
                    CHECK(r.slots.adopt());
                    held = r.slots.current(&held_len);
                    copy.assign(held, held + held_len);
                    CHECK(copy.size() == old_pic.size() + 0 && !memcmp(copy.data(), old_pic.data(), copy.size()));
                    r.keeper.on_bus(bus_description(5000, "camera", "v640").c_str());   /* the stream changes */
                    return true;
                },
                [&](MvLaneSource& s) { send(s, frame(1, n1), 64); CHECK(unchanged()); return true; },   /* the new connection: three pictures */
                [&](MvLaneSource& s) { send(s, frame(2, n2), 64); CHECK(unchanged()); return true; },
                [&](MvLaneSource& s) { send(s, frame(3, n3), 64); CHECK(unchanged()); return true; },
                [&](MvLaneSource&) {
                    CHECK(unchanged());
                    size_t len = 0;
                    if (how == 0) {
                        CHECK(r.slots.current(&len) == nullptr);                       /* nothing, not the old picture */
                    } else {
                        CHECK(r.slots.adopt());
                        const uint8_t* now = r.slots.current(&len);
                        CHECK(now && len == n3.size() && !memcmp(now, n3.data(), len));    /* the newest of the new stream */
                    }
                    return true;
                },
            };
            run_for(r, 40);
            CHECK(r.tr.opens == 2 && r.src.stats().switches >= 1 && r.identity());
            CHECK(r.tr.variants.size() >= 2 && r.tr.variants[0] == "v320" && r.tr.variants[1] == "v640");
        }
    }
}

/* A change that comes while the source is NOT in an open connection (it waits to reconnect, after a connection that ended by itself or an
 * open that failed; or it comes in the very moment the connection ends, or inside open()) drops the old stream's pictures: the finished
 * one that waits, and the one in use (asked: the draw task's next call carries it out, and the bytes it holds do not change meanwhile).
 * The change is a new description, `live` false, a withdrawn description, or a lost link; two buffers and three; the picture
 * waiting or in use.  A picture of the old stream is never taken as the new feed's. */
enum Change { kOtherStream, kLiveFalse, kWithdrawn, kLinkLost, kLinkBlip, kChanges };      /* a blip: the link is down for one look, and up again */
enum Moment { kInWait, kInWaitAfterFailedOpen, kAtTheEnd, kInOpenOk, kInOpenFailed, kAtTheLoopTop, kAtTheLoopTopAfterFailedOpen, kMoments };
static const char* const kChangeName[] = {"other stream", "live false", "withdrawn", "link lost", "link blip"};
static const char* const kMomentName[] = {"in the wait after an end", "in the wait after a failed open", "as the connection ends", "inside an open that succeeds", "inside an open that fails",
                                          "at the top of the loop after a wait", "at the top of the loop after a wait that followed a failed open"};

static void do_change(Rig& r, int kind) {
    if (kind == kOtherStream) r.keeper.on_bus(bus_description(5000, "camera", "v640").c_str());
    else if (kind == kLiveFalse) r.keeper.on_bus(bus_description(5000, "camera", "v320", "false").c_str());
    else if (kind == kWithdrawn) r.keeper.on_bus("{}");
    else if (kind == kLinkLost) r.fh.link = false;
    else r.fh.link_blips = 1;
}

static void one_change(int three, int held_in_use, int moment, int kind) {
    const int fails_before = fails;
    Rig r(4096, three != 0);
    const std::vector<uint8_t> old_pic = jpeg(400, 1), new_pic = jpeg(410, 2);
    CHECK(r.keeper.on_bus(bus_description(5000, "camera", "v320").c_str()) == MvDescEvent::Changed);
    const uint8_t* held = nullptr;
    std::vector<uint8_t> copy;
    bool changed = false, probed = false, adopted_new = false;
    int beats_to_go = 0;
    auto unchanged = [&] { return !held_in_use || (held && !memcmp(held, copy.data(), copy.size())); };
    auto probe = [&] {
        if (!changed || probed) return;
        probed = true;
        CHECK(unchanged());                                                       /* the bytes the draw task holds are not touched */
        size_t len = 0;
        CHECK(r.slots.current(&len) == nullptr);                                  /* nothing of the old stream is shown ... */
        CHECK(!r.slots.ready());                                                  /* ... or waits to be adopted as the new feed's */
        if (kind != kOtherStream && kind != kLinkBlip) r.src.stop();                      /* the others carry on with the same or a new stream */
    };
    auto change = [&] { do_change(r, kind); changed = true; };
    const bool at_open = moment == kInOpenOk || moment == kInOpenFailed;
    const bool failed_open = moment == kInWaitAfterFailedOpen || moment == kInOpenFailed || moment == kAtTheLoopTopAfterFailedOpen;
    if (failed_open) r.tr.fail_open = 2;
    r.tr.steps = {
        [&](MvLaneSource& s) { send(s, frame(1, old_pic), 64); return true; },
        [&](MvLaneSource&) {
            if (held_in_use) {                                                      /* the draw task adopts it and holds the bytes */
                CHECK(r.slots.adopt());
                size_t len = 0;
                held = r.slots.current(&len);
                copy.assign(held, held + len);
                CHECK(len == old_pic.size() && !memcmp(held, old_pic.data(), len));
            } else {
                CHECK(r.slots.ready());                                             /* finished, not adopted */
            }
            if (moment == kAtTheEnd) change();
            return false;                                                           /* the connection ends by itself */
        },
        [&](MvLaneSource& s) { send(s, frame(1, new_pic), 64); return true; },     /* only a new stream gets here */
        [&](MvLaneSource&) {
            CHECK(r.slots.adopt());
            size_t len = 0;
            const uint8_t* now = r.slots.current(&len);
            adopted_new = now && len == new_pic.size() && !memcmp(now, new_pic.data(), len);   /* the new feed's own picture, not the old */
            return true;
        },
    };
    r.tr.on_open = [&] {
        probe();
        if (at_open && r.tr.opens == 2 && !changed) change();
    };
    r.fh.on_sleep = [&](int n) {
        if (!changed && moment == kInWait && n == 2) { change(); return; }
        if (!changed && moment == kInWaitAfterFailedOpen && n == 7) { CHECK(r.tr.opens == 2); change(); return; }
        /* the last slice of a wait (250 ms after the end, then 500 ms after the failed open) and the two beats after it: the wait's own and the loop's */
        if (!changed && ((moment == kAtTheLoopTop && n == 5) || (moment == kAtTheLoopTopAfterFailedOpen && n == 15))) { beats_to_go = 2; return; }
        probe();
    };
    r.fh.on_beat = [&] {
        if (beats_to_go > 0 && --beats_to_go == 0 && !changed) change();
    };
    run_for(r, 400);
    char what[160];
    snprintf(what, sizeof what, "%s buffers, picture %s, %s, %s", three ? "three" : "two", held_in_use ? "in use" : "waiting", kMomentName[moment], kChangeName[kind]);
    if (!probed || ((kind == kOtherStream || kind == kLinkBlip) && !adopted_new) || !r.identity()) { printf("FAIL (%s): probed %d adopted_new %d\n", what, probed, adopted_new); ++fails; }
    if (fails != fails_before) printf("CASE RED: %s\n", what);
}

static void test_change_between_connections() {
    for (int three = 0; three < 2; ++three)
        for (int held = 0; held < 2; ++held)
            for (int moment = 0; moment < kMoments; ++moment)
                for (int kind = 0; kind < kChanges; ++kind) one_change(three, held, moment, kind);
}

/* No change: the connection ended by itself, the description is the same, and the last picture stays while the source reconnects. */
static void test_same_stream_keeps_its_picture() {
    Rig r;
    CHECK(r.keeper.on_bus(bus_description(5000).c_str()) == MvDescEvent::Changed);
    const std::vector<uint8_t> pic = jpeg(300, 3);
    bool seen_at_reconnect = false;
    r.tr.steps = {[&](MvLaneSource& s) { send(s, frame(1, pic), 64); return true; }, [&](MvLaneSource&) { return false; }};
    r.tr.on_open = [&] { if (r.tr.opens == 2) seen_at_reconnect = r.slots.ready(); };
    run_for(r, 400);
    CHECK(r.tr.opens == 2 && seen_at_reconnect);
}

/* stop() does not leave the stream's pictures behind: when run() returns, the waiting one is gone and the one in use is asked to go.
 * Pictures that this source never delivered (the other source's, or none: no description, or a description of another kind) stay. */
static void test_stop_and_the_pictures() {
    for (int three = 0; three < 2; ++three) {
        Rig r(4096, three != 0);
        CHECK(r.keeper.on_bus(bus_description(5000).c_str()) == MvDescEvent::Changed);
        const std::vector<uint8_t> a = jpeg(300, 1), b = jpeg(310, 2);
        r.tr.steps = {[&](MvLaneSource& s) { send(s, frame(1, a), 64); return true; },
                      [&](MvLaneSource&) { CHECK(r.slots.adopt()); return true; },
                      [&](MvLaneSource& s) { send(s, frame(2, b), 64); return true; }};     /* then stop() from the exhausted steps */
        run_for(r, 400);
        CHECK(r.tr.opens == 1 && r.tr.closes == 1);
        CHECK(!r.slots.ready() && r.slots.current(nullptr) == nullptr && r.identity());
    }
    for (int mode = 0; mode < 2; ++mode) {          /* a picture of another source: not ours to drop */
        Rig r;
        if (mode == 0) CHECK(r.keeper.on_bus(http_description().c_str()) == MvDescEvent::Changed);
        MvFrameInfo info;
        CHECK(r.in.deliver(jpeg(200, 5).data(), 200, info));
        run_for(r, 30);
        CHECK(r.tr.opens == 0 && r.slots.ready());
        CHECK(r.slots.adopt() && r.slots.current(nullptr) != nullptr);
    }
}

/* stop() before run() starts is kept: run() returns at once and never clears it; rearm() lets it run again. */
static void test_stop_is_kept() {
    Rig r;
    CHECK(r.keeper.on_bus(bus_description(5000).c_str()) == MvDescEvent::Changed);
    r.fh.sleep_limit = 1000;                         /* a run that is not told to stop ends here, with its sleeps counted */
    r.src.stop();                                    /* before run() starts */
    r.src.run();
    CHECK(r.fh.sleeps == 0 && r.tr.opens == 0);
    r.src.run();                                     /* a stopped source stays stopped */
    CHECK(r.fh.sleeps == 0 && r.tr.opens == 0);
    r.src.rearm();                                   /* now it runs; its transport has nothing to say and stops it */
    r.src.run();
    CHECK(r.tr.opens == 1 && r.fh.sleeps < 1000);
    r.src.run();                                     /* stopped again, by that */
    CHECK(r.tr.opens == 1);
    r.src.rearm();
    r.tr.steps.clear();
    r.tr.next = 0;
    r.fh.sleeps = 0;
    r.src.run();
    CHECK(r.tr.opens == 2);
    /* a stop() while run() is going, from the draw loop's step: the next run() needs a rearm too */
    Rig q;
    CHECK(q.keeper.on_bus(bus_description(5000).c_str()) == MvDescEvent::Changed);
    q.tr.steps = {[&](MvLaneSource& s) { s.stop(); return true; }};
    q.src.run();
    CHECK(q.tr.opens == 1 && q.tr.closes == 1);
    q.tr.steps.clear();
    q.tr.next = 0;
    q.src.run();
    CHECK(q.tr.opens == 1);
}

/* What a stray fragment and a cut message count: a fragment out of place counts out_of_place (and one malformed frame only when it
 * abandons a message in progress); a message cut short by a new one counts one malformed frame. */
static void test_what_a_stray_fragment_counts() {
    Rig r;
    r.attach(5000);
    const std::vector<uint8_t> m = frame(1, jpeg(200, 1));
    r.src.on_data(m.data() + 40, 20, 40, m.size());                      /* no message in progress */
    CHECK(r.src.stats().out_of_place == 1 && r.src.frames().received == 0 && r.src.frames().dropped_malformed == 0);
    r.src.on_data(m.data(), 40, 0, m.size());                            /* a message begins ... */
    r.src.on_data(m.data() + 50, 20, 50, m.size());                      /* ... and the next fragment is not the next offset */
    CHECK(r.src.stats().out_of_place == 2 && r.src.frames().received == 1 && r.src.frames().dropped_malformed == 1);
    CHECK(r.slots.stats().aborted == 1 && !r.slots.ready());             /* the picture that was being written is aborted at once, not shown */
    r.src.on_data(m.data(), 40, 0, m.size());                            /* a message begins ... */
    send(r.src, frame(2, jpeg(200, 2)), 64);                             /* ... and is cut short by another, whole one */
    CHECK(r.src.stats().out_of_place == 2 && r.src.frames().received == 3 && r.src.frames().dropped_malformed == 2 && r.src.frames().accepted == 1);
    CHECK(r.identity());
}

/* The counters another task reads are copied, whole, under the lock the caller gave: every call that changes them takes it, and
 * stats(), frames() and snapshot() each take it once and let it go. */
struct CountLock {
    int locks = 0, unlocks = 0, depth = 0;
    static void lk(void* u) { CountLock* c = (CountLock*)u; ++c->locks; ++c->depth; }
    static void ul(void* u) { CountLock* c = (CountLock*)u; ++c->unlocks; --c->depth; }
};

static void test_counters_under_the_lock() {
    CountLock cl;
    const MvLockOps ops = {CountLock::lk, CountLock::ul, &cl};
    std::vector<uint8_t> b0(4096), b1(4096), b2(4096);
    MvSlots slots(b0.data(), b1.data(), b2.data(), 4096);
    MvIntake in(&slots, nullptr, nullptr);
    MvDescKeeper keeper(kEnv);
    FakeHost fh;
    FakeTransport tr;
    MvLaneSource src(&keeper, &in, &tr, fh.host(), MvLaneSource::kNoSignalAfterMs, &ops);
    MvDescriptor d;
    const std::string text = bus_description(100);
    CHECK(mv_desc_parse(text.c_str(), text.size(), kEnv, d) == MvDescStatus::Ok);
    src.attach(d, fh.now);
    CHECK(cl.locks == 0);                                  /* nothing to publish yet, and nothing is read */
    const std::vector<uint8_t> m = frame(1, jpeg(100));
    send(src, m, 40);                                      /* fragments of one message: each call that counts publishes */
    CHECK(cl.locks > 0 && cl.locks == cl.unlocks && cl.depth == 0);
    int before = cl.locks;
    const MvSourceStats s1 = src.stats();
    CHECK(cl.locks == before + 1 && cl.depth == 0);
    const MvFrameCounters f1 = src.frames();
    CHECK(cl.locks == before + 2 && cl.depth == 0);
    MvSourceStats s2;
    MvFrameCounters f2;
    src.snapshot(s2, f2);
    CHECK(cl.locks == before + 3 && cl.depth == 0 && cl.locks == cl.unlocks);
    CHECK(f1.accepted == 1 && f2.accepted == 1 && f2.received == 1 && s1.connects == s2.connects);
    before = cl.locks;
    src.end_of_connection();
    CHECK(cl.locks > before && cl.depth == 0);             /* a call that changes the counters publishes under the lock */
    before = cl.locks;
    src.tick(fh.now + 100000);                             /* a stall: counted, published */
    CHECK(cl.locks > before && src.stats().stalls == 1);
}

int main() {
    test_golden_frames();
    test_rules();
    test_newest_wins_and_cuts();
    test_same_cut_as_http();
    test_time_and_age();
    test_run_loop();
    test_switching();
    test_switch_with_a_picture_held();
    test_change_between_connections();
    test_same_stream_keeps_its_picture();
    test_stop_and_the_pictures();
    test_stop_is_kept();
    test_what_a_stray_fragment_counts();
    test_counters_under_the_lock();
    printf(fails ? "mv_lane: %d FAILED\n" : "mv_lane: all passed\n", fails);
    return fails ? 1 : 0;
}
