/* Random and cut input against the readers of the camera picture logic (env native_mv_fuzz).
 * Built with the address and undefined-behaviour sanitizers.  Usage: program [inputs [seed]]; the seed is printed.
 * Every input is held in a block of exactly its own size, so a read past its end is found by the address sanitizer.
 *   description   mutated and cut copies of the generated corpus, random bytes, random JSON-looking text; invariants of
 *                 every answer (a chosen variant fits the envelope, an address is one a device may use, a refusal leaves
 *                 nothing), the same answer with white space round the text, no proper prefix of a whole text is a stream;
 *   splitter      multipart streams with noise in the headers and bodies, in two different chunkings: the same pictures
 *                 and counters, every picture whole, nothing past a buffer;
 *   lane source   fragments in and out of order: the identity of the counters after every fragment;
 *   frame header  random bytes. */
#include "mv_core.h"
#include "mv_frame.h"
#include "mv_source.h"
#include "mv_split.h"
#include "net_url.h"

#include "../test/mv_desc_corpus_generated.h"

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>
#include <cstdint>

static int fails = 0;
static uint64_t g_status[4], g_pictures, g_broken, g_lane_accepted, g_lane_dropped, g_frames_ok;
#define CHECK(c) do { if (!(c)) { if (++fails <= 20) printf("FAIL line %d: %s\n", __LINE__, #c); } } while (0)

struct Rng {
    uint64_t s;
    explicit Rng(uint64_t seed) : s(seed ? seed : 1) {}
    uint64_t next() { s ^= s >> 12; s ^= s << 25; s ^= s >> 27; return s * 2685821657736338717ULL; }
    uint32_t below(uint32_t n) { return n ? (uint32_t)(next() % n) : 0; }
    bool coin(uint32_t one_in) { return below(one_in) == 0; }
};

/* a text in a block of exactly its size (plus the NUL every bus text has) */
struct Exact {
    std::vector<char> v;
    explicit Exact(const std::string& s) : v(s.size() + 1) { memcpy(v.data(), s.data(), s.size()); v[s.size()] = '\0'; }
    const char* p() const { return v.data(); }
    size_t n() const { return v.size() - 1; }
};

/* ---------------- the description ---------------- */
static const char* const kBits[] = {"\"", "\\", "{", "}", "[", "]", ",", ":", "null", "true", "false", "1e999", "-0", "NaN", "0", "\\u0000", "\\ud800", "\\u00e9",
                                    "\"id\"", "\"schema\"", "\"live\"", "\"variants\"", "\"url\"", "\"kind\":\"bus\"", " ", "\n", "\xc3\xa9", "\xf0\x9f\x98\x80", "\xff", "\xed\xa0\x80",
                                    "http://", "10.", ".local", "?token=", "@", "#", "%", "composeio.media/1", "[[[[[[[[[[[[[[[[[[", "{\"a\":"};

static std::string mutate(std::string t, Rng& r) {
    const int ops = (int)r.below(5);
    for (int k = 0; k < ops; ++k) {
        const size_t n = t.size();
        switch (r.below(8)) {
        case 0: if (n) t[r.below((uint32_t)n)] ^= (char)(1u << r.below(8)); break;
        case 1: if (n) t[r.below((uint32_t)n)] = (char)r.below(256); break;
        case 2: if (n) { const size_t a = r.below((uint32_t)n); t.erase(a, r.below(8) + 1); } break;
        case 3: t.insert(r.below((uint32_t)n + 1), kBits[r.below((uint32_t)(sizeof kBits / sizeof kBits[0]))]); break;
        case 4: t.resize(r.below((uint32_t)n + 1)); break;
        case 5: if (n) { const size_t a = r.below((uint32_t)n), l = r.below(40) + 1; t.insert(r.below((uint32_t)n + 1), t.substr(a, l)); } break;
        case 6: t.insert(r.below((uint32_t)n + 1), std::string(r.below(30), ' ')); break;
        default: if (n) { const size_t a = r.below((uint32_t)n); t.insert(a, 1, (char)r.below(128)); } break;
        }
        if (t.size() > 1300) t.resize(1300);
    }
    return t;
}

static std::string random_text(Rng& r) {
    const uint32_t n = r.below(1100);
    std::string s(n, '\0');
    const bool json_like = r.coin(2);
    for (uint32_t i = 0; i < n; ++i) s[i] = json_like ? "{}[],:\"\\ 0123456789.-eEtruflsnaN"[r.below(31)] : (char)r.below(256);
    return s;
}

static bool ranges_ok(const MvDescriptor& d, const MvEnvelope& e) {
    const uint32_t cap = e.max_frame_bytes ? e.max_frame_bytes : kMvFrameBytesCeiling;
    if (!d.supported || d.width < 1 || d.height < 1 || d.width > e.max_width || d.height > e.max_height) return false;
    if (d.max_frame_bytes < 1 || d.max_frame_bytes > cap || d.rate < 0.0f || d.rate > 240.0f) return false;
    if (!d.variant[0] || strlen(d.variant) > 32 || d.variant[0] < 'a' || d.variant[0] > 'z') return false;
    if (d.kind == MvKind::Bus) return e.bus && d.lane[0] && !d.url[0];
    if (d.kind != MvKind::Http || !e.http || d.lane[0]) return false;
    NetHttpUrl u;
    if (!net_parse_http_url(d.url, &u) || u.host_len != d.host_len || u.port != d.port || u.path_off != d.path_off || u.numeric != d.numeric) return false;
    char host[64];
    return mv_desc_host(d, host, sizeof host) ? (!d.numeric || net_address_allowed(host)) : (!d.numeric && d.host_len < 64 ? false : true);
}

static void one_description(const std::string& text, const MvEnvelope& env, bool whole_object) {
    Exact t(text);
    MvDescriptor d, again;
    const MvDescStatus s = mv_desc_parse(t.p(), t.n(), env, d);
    ++g_status[(int)s];
    CHECK(mv_desc_parse(t.p(), t.n(), env, again) == s && !memcmp(&d.kind, &again.kind, sizeof d.kind) && !strcmp(d.url, again.url));   /* the same answer twice */
    if (s == MvDescStatus::Ok && !(ranges_ok(d, env) && t.n() <= kMvDescMax) && fails < 3)
        printf("ranges: kind %d id[%s] %ux%u max %u rate %f host_len %u url[%s] [%s]\n", (int)d.kind, d.variant, d.width, d.height, d.max_frame_bytes, d.rate, d.host_len, d.url, text.substr(0, 200).c_str());
    if (s == MvDescStatus::Ok) CHECK(ranges_ok(d, env) && t.n() <= kMvDescMax);
    else CHECK(!d.supported && d.kind == MvKind::None && !d.url[0] && !d.variant[0]);
    if (t.n() + 4 <= kMvDescMax) {                                              /* white space round the text changes nothing */
        Exact padded(" \t" + text + "\r\n");
        MvDescriptor p;
        const MvDescStatus ps = mv_desc_parse(padded.p(), padded.n(), env, p);
        if (ps != s && fails < 3) printf("padded %d vs %d for [%s]\n", (int)ps, (int)s, text.substr(0, 150).c_str());
        CHECK(ps == s);
    }
    if (s == MvDescStatus::Ok && whole_object && t.n() > 0 && text.back() == '}') {   /* a cut of a whole object is never a stream */
        const size_t cut = text.size() - 1 - (size_t)(text.size() > 20 ? (uint64_t)text.size() % 7 : 0);
        Exact c(text.substr(0, cut));
        MvDescriptor q;
        const MvDescStatus cs = mv_desc_parse(c.p(), c.n(), env, q);
        CHECK(cs == MvDescStatus::Bad || cs == MvDescStatus::Gone);
    }
}

static const MvEnvelope kEnvs[] = {{360, 360, 48000, true, false}, {1024, 1024, 0, true, false}, {1280, 1024, 0, true, true}, {640, 480, 65536, false, true}};

static uint64_t fuzz_descriptions(uint64_t count, Rng& r) {
    uint64_t n = 0;
    std::vector<std::string> base;
    for (int i = 0; i < kMvCorpusCaseCount; ++i) base.emplace_back(kMvCorpusCases[i].text, kMvCorpusCases[i].len);
    MvDescKeeper keeper(kEnvs[2]);
    for (; n < count; ++n) {
        const MvEnvelope& env = kEnvs[r.below(4)];
        std::string t;
        const uint32_t how = r.below(10);
        if (how < 6) t = mutate(base[r.below((uint32_t)base.size())], r);
        else if (how < 7) t = random_text(r);
        else if (how < 8) t = base[r.below((uint32_t)base.size())];
        else if (how < 9) { const std::string& b = base[r.below((uint32_t)base.size())]; t = b.substr(0, r.below((uint32_t)b.size() + 1)); }   /* a cut */
        else {                                                                                                                              /* a splice */
            const std::string &x = base[r.below((uint32_t)base.size())], &y = base[r.below((uint32_t)base.size())];
            t = x.substr(0, x.size() < 40 ? x.size() : 40) + y.substr(y.size() < 30 ? y.size() : 30);
        }
        one_description(t, env, how == 7);
        if (n % 64 == 0) {                                                      /* the keeper and the stored copy on the same input */
            Exact e(t);
            keeper.on_bus(e.p());
            uint8_t rec[kMvStoreMax];
            size_t k = 0;
            if (keeper.take_store(rec, sizeof rec, &k)) {
                MvDescKeeper fresh(kEnvs[2]);
                CHECK(fresh.load_stored(rec, k) && fresh.present() == keeper.present() && fresh.supported() == keeper.supported());
                if (k > 1) { rec[r.below((uint32_t)k)] ^= (uint8_t)(1u + r.below(255)); CHECK(!MvDescKeeper(kEnvs[2]).load_stored(rec, k)); }
            }
        }
    }
    return n;
}

/* ---------------- the splitter ---------------- */
struct Collected {
    std::vector<std::string> pictures;
    int bad_ends = 0;
    std::vector<uint8_t> buf;
    size_t cap = 2000;
    int64_t last_seq = -1;
};
static uint8_t* sink_begin(void* u, const MvPartInfo&, size_t* cap) {
    Collected* c = (Collected*)u;
    c->buf.assign(c->cap, 0xEE);
    *cap = c->cap;
    return c->buf.data();
}
static void sink_end(void* u, const MvPartInfo& i, size_t len, bool ok) {
    Collected* c = (Collected*)u;
    if (ok) {
        c->pictures.emplace_back((const char*)c->buf.data(), len);
        c->last_seq = i.sequence;
    } else {
        ++c->bad_ends;
    }
}

static std::string random_stream(Rng& r) {
    static const char* const kLines[] = {"Content-Type: image/jpeg", "X-Junk: abc", "Content-Length: 12abc", "Content-Length: -4", "Content-Length: 0", "Content-Length: 99999999999999999999",
                                         "X-Sequence: 4294967295", "X-Sequence: x", "X-Capture-Time: 2026-12-25T00:07:14.845Z", "X-Capture-Time: 2026-02-30T00:00:00Z", "X-Capture-Time: 1e9", "Content-length:7"};
    std::string s;
    const int parts = (int)r.below(6) + 1;
    for (int p = 0; p < parts; ++p) {
        if (r.coin(8)) s += std::string(r.below(300), (char)('a' + r.below(26))) + "\r\n";          /* a long line of noise */
        s += r.coin(10) ? "-x\r\n" : (r.coin(12) ? "\r\n" : "--b\r\n");
        std::string body(r.below(1500) + 2, '\0');
        for (size_t i = 0; i < body.size(); ++i) body[i] = (char)r.below(256);
        if (!r.coin(6)) { body[0] = (char)0xFF; body[1] = (char)0xD8; }
        if (!r.coin(6)) { body[body.size() - 2] = (char)0xFF; body[body.size() - 1] = (char)0xD9; }
        if (!r.coin(5)) s += "Content-Length: " + std::to_string(r.coin(6) ? body.size() + r.below(40) - 20 : body.size()) + "\r\n";
        for (int k = (int)r.below(3); k > 0; --k) { s += kLines[r.below(sizeof kLines / sizeof kLines[0])]; s += r.coin(5) ? "\n" : "\r\n"; }
        s += "\r\n";
        s += body;
        if (r.coin(3)) s += "\r\n";
        if (r.coin(20)) s.resize(r.below((uint32_t)s.size() + 1));                                       /* a cut */
    }
    return s;
}

static void feed_in_chunks(MvSplitter& sp, const std::string& s, Rng& r, bool single) {
    size_t i = 0;
    while (i < s.size()) {
        const size_t n = single ? 1 : 1 + r.below(700);
        const size_t take = n < s.size() - i ? n : s.size() - i;
        std::vector<uint8_t> chunk(s.begin() + (long)i, s.begin() + (long)(i + take));               /* its own block: no read past it */
        sp.feed(chunk.data(), chunk.size());
        i += take;
    }
}

static uint64_t fuzz_splitter(uint64_t count, Rng& r) {
    for (uint64_t n = 0; n < count; ++n) {
        const std::string s = random_stream(r);
        Collected a, b;
        a.cap = b.cap = 500 + r.below(3000);
        MvSink sa{sink_begin, sink_end, &a}, sb{sink_begin, sink_end, &b};
        if (r.coin(4)) sa.max_len = sb.max_len = 300 + r.below(1500);
        MvSplitter x(sa), y(sb);
        feed_in_chunks(x, s, r, false);
        feed_in_chunks(y, s, r, r.coin(3));                                                              /* a different cutting, sometimes byte by byte */
        const MvSplitCounters &cx = x.counters(), &cy = y.counters();
        g_pictures += a.pictures.size(); g_broken += (uint64_t)a.bad_ends;
        CHECK(a.pictures == b.pictures && cx.pictures == cy.pictures && cx.broken == cy.broken && cx.header == cy.header && cx.oversize == cy.oversize);
        CHECK(cx.pictures == a.pictures.size() && (uint64_t)a.bad_ends == cx.broken);
        for (const std::string& p : a.pictures) CHECK(p.size() >= 4 && (uint8_t)p[0] == 0xFF && (uint8_t)p[1] == 0xD8 && (uint8_t)p[p.size() - 2] == 0xFF && (uint8_t)p[p.size() - 1] == 0xD9 && p.size() <= a.cap);
        x.reset();
        if (r.coin(50)) feed_in_chunks(x, s, r, false);
    }
    return count;
}

/* ---------------- the lane source ---------------- */
static uint32_t fz_now = 0;
static uint32_t fz_clock(void*) { return fz_now; }
static bool fz_link(void*) { return true; }
static void fz_sleep(void*, uint32_t) {}
struct NoTransport : MvLaneTransport {
    bool open(const char*, const char*) override { return false; }
    bool pump(MvLaneSource&, uint32_t) override { return false; }
    void close() override {}
};

static uint64_t fuzz_lane(uint64_t count, Rng& r) {
    std::vector<uint8_t> b0(3000), b1(3000), b2(3000);
    MvSlots slots(b0.data(), b1.data(), b2.data(), 3000);
    MvIntake in(&slots, nullptr, nullptr);
    MvDescKeeper keeper(kEnvs[2]);
    NoTransport nt;
    MvSourceHost host{fz_clock, fz_link, fz_sleep, nullptr, nullptr};
    MvLaneSource src(&keeper, &in, &nt, host);
    MvDescriptor d;
    const char* text = "{\"schema\":\"composeio.media/1\",\"live\":true,\"variants\":[{\"id\":\"v\",\"codec\":\"jpeg\",\"width\":64,\"height\":48,\"max_fps\":30,\"max_frame_bytes\":2000,"
                       "\"transport\":{\"kind\":\"bus\",\"lane\":\"cam\"}}],\"updated_at\":1.0}";
    CHECK(mv_desc_parse(text, kEnvs[2], d) == MvDescStatus::Ok);
    src.attach(d, 0);
    uint32_t seq = 0;
    for (uint64_t n = 0; n < count; ++n) {
        std::vector<uint8_t> m(r.below(r.coin(10) ? 40 : 2200));
        for (auto& c : m) c = (uint8_t)r.below(256);
        if (m.size() >= 30 && !r.coin(6)) {                                                                 /* a frame, more or less */
            memcpy(m.data(), "CMED", 4);
            m[4] = r.coin(30) ? (uint8_t)r.below(4) : 1;
            m[5] = r.coin(10) ? (uint8_t)r.below(256) : 28;
            const uint32_t sq = r.coin(4) ? (uint32_t)r.next() : ++seq;
            for (int i = 0; i < 4; ++i) m[6 + i] = (uint8_t)(sq >> (8 * i));
            if (!r.coin(4)) { m[28] = 0xFF; m[29] = 0xD8; m[m.size() - 2] = 0xFF; m[m.size() - 1] = 0xD9; }
        }
        fz_now += r.below(900);
        size_t off = 0;
        const bool lose = r.coin(12);
        do {
            size_t take = 1 + r.below(r.coin(5) ? 30 : 900);
            if (take > m.size() - off) take = m.size() - off;
            std::vector<uint8_t> chunk(m.begin() + (long)off, m.begin() + (long)(off + take));
            size_t o = off, total = m.size();
            if (lose && r.coin(3)) o += 1 + r.below(5);                                                      /* a fragment out of place */
            if (lose && r.coin(8)) total += 1;
            src.on_data(chunk.data(), chunk.size(), o, total);
            off += take;
            if (r.coin(4)) slots.adopt();
            const MvFrameCounters& c = src.frames();
            const MvSlotStats st = slots.stats();
            CHECK(c.received == c.accepted + c.dropped_malformed + c.dropped_oversize + c.dropped_out_of_order && st.written == c.accepted);
            if (c.accepted != st.adopted + st.replaced + st.rejected + (slots.ready() ? 1u : 0u) && fails < 4)
                printf("acc %u adopted %u replaced %u rejected %u ready %d written %u aborted %u\n", c.accepted, st.adopted, st.replaced, st.rejected, (int)slots.ready(), st.written, st.aborted);
            CHECK(c.accepted == st.adopted + st.replaced + st.rejected + (slots.ready() ? 1u : 0u));
        } while (off < m.size());
        src.tick(fz_now);
        if (r.coin(40)) src.end_of_connection();
    }
    g_lane_accepted = src.frames().accepted;
    g_lane_dropped = src.frames().received - src.frames().accepted;
    return count;
}

static uint64_t fuzz_frames(uint64_t count, Rng& r) {
    for (uint64_t n = 0; n < count; ++n) {
        std::vector<uint8_t> m(r.below(120));
        for (auto& c : m) c = (uint8_t)r.below(256);
        if (m.size() >= 6 && r.coin(2)) { memcpy(m.data(), "CMED", 4); m[4] = 1; }
        MvFrameHeader h;
        const uint8_t* codec = nullptr;
        size_t len = 0;
        const MvFrameVerdict v = mv_frame_decode(m.data(), m.size(), r.coin(2) ? 0 : r.below(100), &h, &codec, &len);
        if (v == MvFrameVerdict::Ok) ++g_frames_ok;
        if (v == MvFrameVerdict::Ok) CHECK(codec >= m.data() + 28 && codec + len == m.data() + m.size() && len >= 1 && h.header_length >= 28);
    }
    return count;
}

int main(int argc, char** argv) {
    const uint64_t count = argc > 1 ? strtoull(argv[1], nullptr, 10) : 100000;
    const uint64_t seed = argc > 2 ? strtoull(argv[2], nullptr, 10) : 20261227ULL;
    printf("mv_fuzz: seed %llu, %llu inputs for each reader\n", (unsigned long long)seed, (unsigned long long)count);
    Rng r(seed);
    const uint64_t a = fuzz_descriptions(count, r);
    const uint64_t b = fuzz_splitter(count, r);
    const uint64_t c = fuzz_lane(count, r);
    const uint64_t d = fuzz_frames(count, r);
    printf("mv_fuzz: descriptions %llu, multipart streams %llu, lane messages %llu, frame headers %llu; ", (unsigned long long)a, (unsigned long long)b,
           (unsigned long long)c, (unsigned long long)d);
    printf(fails ? "%d FAILED\n" : "no failure\n", fails);
    printf("mv_fuzz: descriptions ok %llu unsupported %llu gone %llu bad %llu; pictures %llu, broken %llu; lane frames accepted %llu, dropped %llu; frame headers ok %llu\n",
           (unsigned long long)g_status[0], (unsigned long long)g_status[1], (unsigned long long)g_status[2], (unsigned long long)g_status[3],
           (unsigned long long)g_pictures, (unsigned long long)g_broken, (unsigned long long)g_lane_accepted, (unsigned long long)g_lane_dropped,
           (unsigned long long)g_frames_ok);
    return fails ? 1 : 0;
}
