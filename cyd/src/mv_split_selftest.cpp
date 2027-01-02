/* Host test of the multipart splitter (env native_mv_split).  Exit 0 = all pass.
 * Chunks of every size, cut and broken pictures, oversize, resynchronisation, the capture time. */
#include "mv_split.h"

#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>
#include <algorithm>

static int fails = 0;
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++fails; } } while (0)

/* A picture of n bytes: FF D8, a recognisable fill by seed, FF D9. */
static std::string pic(size_t n, unsigned seed) {
    std::string s(n, '\0');
    s[0] = (char)0xFF; s[1] = (char)0xD8;
    for (size_t i = 2; i + 2 < n; ++i) {
        unsigned v = (unsigned)(i * 131u + seed * 17u) & 0xFF;
        s[i] = (char)v;                         /* may contain \r \n and "--": the splitter must not care */
    }
    s[n - 2] = (char)0xFF; s[n - 1] = (char)0xD9;
    return s;
}

static std::string part(const std::string& body, int64_t seq, const char* extra = "", bool crlf_after = true,
                        const char* boundary = "--camserverframe") {
    char h[256];
    snprintf(h, sizeof h, "%s\r\nContent-Type: image/jpeg\r\nContent-Length: %zu\r\nX-Sequence: %lld\r\nX-Capture-Time: %lld.5\r\n%s\r\n",
             boundary, body.size(), (long long)seq, (long long)(1000 + seq), extra);
    return std::string(h) + body + (crlf_after ? "\r\n" : "");
}

struct Cap {
    size_t buf_cap = 64 * 1024;
    std::vector<uint8_t> buf = std::vector<uint8_t>(64 * 1024);
    std::vector<std::string> got;     /* delivered ok pictures */
    std::vector<int64_t> seqs;
    int bad_end = 0;
    int begins = 0;
};
static uint8_t* cb_begin(void* u, const MvPartInfo&, size_t* cap) {
    Cap* c = (Cap*)u; ++c->begins; *cap = c->buf_cap; return c->buf.data();
}
static void cb_end(void* u, const MvPartInfo& i, size_t len, bool ok) {
    Cap* c = (Cap*)u;
    if (ok) { c->got.emplace_back((const char*)c->buf.data(), len); c->seqs.push_back(i.sequence); }
    else ++c->bad_end;
}

static void feed_chunks(MvSplitter& sp, const std::string& s, size_t chunk) {
    for (size_t i = 0; i < s.size(); i += chunk) sp.feed((const uint8_t*)s.data() + i, std::min(chunk, s.size() - i));
}

int main() {
    /* three pictures, every chunk size from 1 to the whole stream */
    std::vector<std::string> pics = {pic(500, 1), pic(37, 2), pic(2000, 3)};
    std::string stream;
    for (size_t k = 0; k < pics.size(); ++k) stream += part(pics[k], (int64_t)k);
    bool all_chunks_ok = true;
    for (size_t chunk = 1; chunk <= stream.size() + 3; ++chunk) {
        Cap cap;
        MvSplitter sp({cb_begin, cb_end, &cap});
        feed_chunks(sp, stream, chunk);
        if (cap.got != pics || cap.seqs != std::vector<int64_t>({0, 1, 2}) || sp.counters().pictures != 3 ||
            sp.counters().broken || sp.counters().header || sp.counters().oversize || sp.counters().cut) {
            printf("chunk %zu failed: got %zu pictures\n", chunk, cap.got.size());
            all_chunks_ok = false;
        }
    }
    CHECK(all_chunks_ok);

    /* the server sends no CRLF after a body: the next boundary follows at once */
    {
        std::string s = part(pics[0], 0, "", false) + part(pics[1], 1, "", false) + part(pics[2], 2, "", false);
        bool ok = true;
        for (size_t chunk : {1u, 3u, 7u, 100u, 100000u}) {
            Cap cap; MvSplitter sp({cb_begin, cb_end, &cap});
            feed_chunks(sp, s, chunk);
            ok = ok && cap.got == pics;
        }
        CHECK(ok);
    }

    /* X-Capture-Time is parsed */
    {
        double t = -1; int64_t seq = -2;
        struct L { static void e(void*, const MvPartInfo&, size_t, bool) {} };
        static MvPartInfo seen;
        struct B { static uint8_t* b(void* u, const MvPartInfo& i, size_t* cap) { seen = i; static uint8_t m[4096]; *cap = sizeof m; (void)u; return m; } };
        MvSplitter sp({B::b, L::e, nullptr});
        std::string s = part(pic(100, 9), 41);
        sp.feed((const uint8_t*)s.data(), s.size());
        t = seen.capture_time; seq = seen.sequence;
        CHECK(seq == 41 && t > 1040.4 && t < 1041.6 && seen.length == 100);
    }

    /* a stream cut at every byte offset: only whole pictures come out, never a partial one, never a crash */
    {
        bool ok = true;
        for (size_t cut = 0; cut <= stream.size(); ++cut) {
            Cap cap; MvSplitter sp({cb_begin, cb_end, &cap});
            sp.feed((const uint8_t*)stream.data(), cut);
            sp.reset();
            for (const std::string& g : cap.got) {
                bool known = false;
                for (const std::string& p : pics) known = known || g == p;
                ok = ok && known;
            }
            /* count of whole pictures in the first `cut` bytes */
            size_t pos = 0, whole = 0;
            for (size_t k = 0; k < pics.size(); ++k) {
                const size_t end = pos + part(pics[k], (int64_t)k).size() - 2;   /* body end, CRLF not needed */
                if (cut >= end) ++whole;
                pos += part(pics[k], (int64_t)k).size();
            }
            ok = ok && cap.got.size() == whole;
        }
        CHECK(ok);
    }
    /* a cut inside a body counts as cut and tells the sink the buffer is void */
    {
        Cap cap; MvSplitter sp({cb_begin, cb_end, &cap});
        std::string s = part(pics[2], 5);
        sp.feed((const uint8_t*)s.data(), s.size() / 2);
        sp.reset();
        CHECK(sp.counters().cut == 1 && cap.got.empty() && cap.bad_end == 1 && sp.counters().pictures == 0);
        /* and the splitter works after the reset */
        std::string t = part(pics[0], 6);
        sp.feed((const uint8_t*)t.data(), t.size());
        CHECK(cap.got.size() == 1 && cap.got[0] == pics[0]);
    }

    /* broken pictures: no SOI, no EOI, text body; each counted, none delivered, the next good one still arrives */
    {
        Cap cap; MvSplitter sp({cb_begin, cb_end, &cap});
        std::string noeoi = pic(300, 4); noeoi[299] = 0x00;
        std::string nosoi = pic(300, 5); nosoi[0] = 'X';
        std::string text(120, 'a');
        std::string s = part(noeoi, 1) + part(nosoi, 2) + part(text, 3) + part(pics[1], 4);
        feed_chunks(sp, s, 13);
        CHECK(cap.got.size() == 1 && cap.got[0] == pics[1]);
        CHECK(sp.counters().broken == 3 && sp.counters().pictures == 1 && sp.counters().header == 0);
    }

    /* a Content-Length that is too long swallows the next boundary: the picture is broken, the splitter finds the next real one */
    {
        Cap cap; MvSplitter sp({cb_begin, cb_end, &cap});
        std::string a = pic(400, 7);
        char h[200];
        snprintf(h, sizeof h, "--camserverframe\r\nContent-Length: %zu\r\n\r\n", a.size() + 60);
        std::string s = std::string(h) + a + "\r\n";
        s += part(pics[1], 2) + part(pics[0], 3) + part(pics[2], 4);
        feed_chunks(sp, s, 29);
        CHECK(sp.counters().broken >= 1);
        CHECK(cap.got.size() >= 1 && cap.got.back() == pics[2]);
        for (const std::string& g : cap.got) { bool known = false; for (const std::string& p : pics) known = known || g == p; CHECK(known); }
    }

    /* a Content-Length that is too short: broken, then resynchronised */
    {
        Cap cap; MvSplitter sp({cb_begin, cb_end, &cap});
        std::string a = pic(400, 8);
        char h[200];
        snprintf(h, sizeof h, "--camserverframe\r\nContent-Length: %zu\r\n\r\n", a.size() - 50);
        std::string s = std::string(h) + a + "\r\n" + part(pics[1], 2) + part(pics[0], 3);
        feed_chunks(sp, s, 11);
        CHECK(sp.counters().broken >= 1);
        CHECK(cap.got.size() >= 1 && cap.got.back() == pics[0]);
    }

    /* oversize: skipped by length, counted, the next picture arrives, no buffer overrun */
    {
        Cap cap; cap.buf_cap = 1000;
        MvSplitter sp({cb_begin, cb_end, &cap});
        std::string big = pic(5000, 3);
        std::string s = part(pics[0], 1) + part(big, 2) + part(pics[1], 3);
        feed_chunks(sp, s, 17);
        CHECK(sp.counters().oversize == 1);
        CHECK(cap.got.size() == 2 && cap.got[0] == pics[0] && cap.got[1] == pics[1]);
        CHECK(sp.counters().pictures == 2);
        /* exactly at the limit is accepted, one over is not */
        Cap c2; c2.buf_cap = 500;
        MvSplitter s2({cb_begin, cb_end, &c2});
        std::string e = part(pics[0], 1) + part(pic(501, 1), 2);
        s2.feed((const uint8_t*)e.data(), e.size());
        CHECK(c2.got.size() == 1 && s2.counters().oversize == 1);
    }

    /* max_len: too long a part is skipped without asking for a buffer */
    {
        Cap cap; cap.buf_cap = 100000;
        MvSink sk{cb_begin, cb_end, &cap}; sk.max_len = 1000;
        MvSplitter sp(sk);
        std::string s = part(pics[0], 1) + part(pic(5000, 3), 2) + part(pics[1], 3);
        feed_chunks(sp, s, 17);
        CHECK(sp.counters().oversize == 1 && cap.begins == 2 && cap.got.size() == 2);
    }

    /* a sink that declines (no buffer) is treated as oversize */
    {
        struct D { static uint8_t* b(void*, const MvPartInfo&, size_t*) { return nullptr; } static void e(void*, const MvPartInfo&, size_t, bool) {} };
        MvSplitter sp({D::b, D::e, nullptr});
        std::string s = part(pics[0], 1) + part(pics[1], 2);
        feed_chunks(sp, s, 5);
        CHECK(sp.counters().oversize == 2 && sp.counters().pictures == 0);
    }

    /* header trouble: no Content-Length, zero length, huge length, over-long line, garbage between parts */
    {
        Cap cap; MvSplitter sp({cb_begin, cb_end, &cap});
        std::string s;
        s += "--camserverframe\r\nContent-Type: image/jpeg\r\n\r\n" + pics[0];             /* no length */
        s += "\r\n--camserverframe\r\nContent-Length: 0\r\n\r\n";
        s += "--camserverframe\r\nContent-Length: 99999999999\r\n\r\n";
        s += "--camserverframe\r\nX-Junk: " + std::string(600, 'j') + "\r\nContent-Length: 10\r\n\r\n";
        s += "garbage line\r\nmore garbage\r\n";
        s += part(pics[1], 7);
        feed_chunks(sp, s, 9);
        CHECK(sp.counters().header >= 4);
        CHECK(cap.got.size() == 1 && cap.got[0] == pics[1]);
    }

    /* a body that holds "\r\n--camserverframe" itself (can happen in entropy data) is not a boundary */
    {
        std::string b = pic(300, 1);
        const char* trap = "\r\n--camserverframe\r\nContent-Length: 4\r\n\r\n";
        b.replace(100, strlen(trap), trap);
        Cap cap; MvSplitter sp({cb_begin, cb_end, &cap});
        std::string s = part(b, 1) + part(pics[1], 2);
        feed_chunks(sp, s, 3);
        CHECK(cap.got.size() == 2 && cap.got[0] == b && cap.got[1] == pics[1]);
    }

    /* many pictures through a small steady buffer: counters add up */
    {
        Cap cap; MvSplitter sp({cb_begin, cb_end, &cap});
        std::string s;
        for (int k = 0; k < 200; ++k) s += part(pic(100 + (size_t)(k * 37 % 900), (unsigned)k), k);
        feed_chunks(sp, s, 1024);
        CHECK(sp.counters().pictures == 200 && cap.got.size() == 200);
    }


    /* what the headers may say: plain digits, nothing else counts as a number */
    {
        static MvPartInfo seen;
        static int ends;
        struct B { static uint8_t* b(void*, const MvPartInfo& i, size_t* cap) { seen = i; static uint8_t m[4096]; *cap = sizeof m; return m; } };
        struct E { static void e(void*, const MvPartInfo&, size_t, bool ok) { ends += ok ? 1 : 0; } };
        auto run = [&](const std::string& headers) {
            MvSplitter sp({B::b, E::e, nullptr});
            seen = MvPartInfo();
            ends = 0;
            const std::string body = pic(40, 1);
            const std::string s = "--b\r\n" + headers + "\r\n" + body + "\r\n";
            sp.feed((const uint8_t*)s.data(), s.size());
            return sp.counters();
        };
        const std::string cl = "Content-Length: 40\r\n";
        CHECK(run(cl + "X-Sequence: 4294967295\r\n").pictures == 1 && seen.sequence == 4294967295LL);       /* 2^32 - 1 is a sequence, not none */
        CHECK(run(cl + "X-Sequence: 9223372036854775807\r\n").pictures == 1 && seen.sequence == INT64_MAX);
        CHECK(run(cl + "X-Sequence: 9223372036854775808\r\n").pictures == 1 && seen.sequence == -1);
        CHECK(run(cl + "X-Sequence: 99999999999999999999999\r\n").pictures == 1 && seen.sequence == -1);
        CHECK(run(cl + "X-Sequence: 12abc\r\n").pictures == 1 && seen.sequence == -1);
        CHECK(run(cl + "X-Sequence: -5\r\n").pictures == 1 && seen.sequence == -1);
        CHECK(run(cl + "X-Sequence: \r\n").pictures == 1 && seen.sequence == -1);
        CHECK(run(cl + "X-Sequence:   7  \r\n").pictures == 1 && seen.sequence == 7);
        CHECK(run(cl).pictures == 1 && seen.sequence == -1 && seen.capture_time < 0);
        CHECK(run("Content-Length:  40  \r\n").pictures == 1 && seen.length == 40);
        CHECK(run("content-length: 40\r\n").pictures == 1);
        for (const char* bad : {"12abc", "0x28", "+40", "-40", "4 0", "40.0", "", "4e1", "99999999999999999999999"}) {
            const MvSplitCounters c = run(std::string("Content-Length: ") + bad + "\r\n");
            if (c.pictures != 0 || c.header == 0) printf("Content-Length: %s was read\n", bad);
            CHECK(c.pictures == 0 && c.header >= 1 && ends == 0);
        }
        CHECK(run(cl + "Content-Length: 40\r\n").pictures == 1);                                           /* the same twice */
        CHECK(run(cl + "Content-Length: 41\r\n").pictures == 0);                                           /* two values: no length */
        CHECK(run("Content-Length: 41\r\n" + cl).header >= 1);
        CHECK(run(cl + "Content-Length: 41\r\n" + cl).pictures == 0);                                      /* a third does not mend it */
    }

    /* X-Capture-Time as the camera service writes it: ISO 8601 UTC ("2026-12-25T00:07:14.845Z"); plain seconds are read too */
    {
        CHECK(fabs(mv_parse_capture_time("2026-12-25T00:07:14.845Z") - 1798157234.845) < 0.0005);
        CHECK(fabs(mv_parse_capture_time(" 2026-12-25T00:07:14.845Z") - 1798157234.845) < 0.0005);   /* the space after the colon */
        CHECK(fabs(mv_parse_capture_time("2026-12-25T00:07:14.5Z") - 1798157234.5) < 0.0005);
        CHECK(fabs(mv_parse_capture_time("2026-12-25T00:07:14Z") - 1798157234.0) < 0.0005);
        CHECK(fabs(mv_parse_capture_time("2000-02-29T23:59:59Z") - 951868799.0) < 0.0005);           /* a leap day */
        CHECK(fabs(mv_parse_capture_time("1970-01-01T00:00:00Z")) < 0.0005);
        CHECK(fabs(mv_parse_capture_time("1798157234.25") - 1798157234.25) < 0.0005);               /* plain seconds */
        CHECK(fabs(mv_parse_capture_time("1000.5") - 1000.5) < 0.0005);
        CHECK(mv_parse_capture_time("") < 0 && mv_parse_capture_time("soon") < 0);                  /* absent / junk: -1 */
        CHECK(mv_parse_capture_time("2026-13-25T00:07:14Z") < 0 && mv_parse_capture_time("2026-12-32T00:07:14Z") < 0);
        CHECK(mv_parse_capture_time("2026-12-25T25:07:14Z") < 0);
        /* each month, leap days, century years: the figure Python's datetime gives */
        static const struct { const char* t; double v; } kDates[] = {
            {"2026-01-01T00:00:00Z", 1767225600.0},
            {"2026-02-01T00:00:00Z", 1769904000.0},
            {"2026-03-01T00:00:00Z", 1772323200.0},
            {"2026-04-01T00:00:00Z", 1775001600.0},
            {"2026-05-01T00:00:00Z", 1777593600.0},
            {"2026-06-01T00:00:00Z", 1780272000.0},
            {"2026-07-01T00:00:00Z", 1782864000.0},
            {"2026-08-01T00:00:00Z", 1785542400.0},
            {"2026-09-01T00:00:00Z", 1788220800.0},
            {"2026-10-01T00:00:00Z", 1790812800.0},
            {"2026-11-01T00:00:00Z", 1793491200.0},
            {"2026-12-01T00:00:00Z", 1796083200.0},
            {"2024-02-29T12:00:00Z", 1709208000.0},
            {"2024-03-01T00:00:00Z", 1709251200.0},
            {"2000-02-29T23:59:59Z", 951868799.0},
            {"2000-03-01T00:00:00Z", 951868800.0},
            {"1999-12-31T23:59:59Z", 946684799.0},
            {"2100-03-01T00:00:00Z", 4107542400.0},
            {"2100-02-28T00:00:00Z", 4107456000.0},
            {"2026-12-31T23:59:59Z", 1798761599.0},
            {"2038-01-19T03:14:07Z", 2147483647.0},
            {"2262-04-11T23:47:16Z", 9223372036.0},
        };
        for (const auto& d : kDates) { if (mv_parse_capture_time(d.t) != d.v) printf("capture time %s is not %.0f\n", d.t, d.v); CHECK(mv_parse_capture_time(d.t) == d.v); }
        /* only a date and time that exist, a Z or nothing, and nothing after */
        CHECK(mv_parse_capture_time("2026-02-30T00:00:00Z") < 0 && mv_parse_capture_time("2026-02-29T00:00:00Z") < 0);
        CHECK(mv_parse_capture_time("2100-02-29T00:00:00Z") < 0 && mv_parse_capture_time("2024-02-29T00:00:00Z") > 0);
        CHECK(mv_parse_capture_time("2026-04-31T00:00:00Z") < 0 && mv_parse_capture_time("2026-04-30T00:00:00Z") > 0);
        CHECK(mv_parse_capture_time("2026-00-10T00:00:00Z") < 0 && mv_parse_capture_time("2026-12-00T00:00:00Z") < 0);
        CHECK(mv_parse_capture_time("1969-12-31T23:59:59Z") < 0 && mv_parse_capture_time("1970-01-01T00:00:00Z") == 0);
        CHECK(mv_parse_capture_time("2026-12-25T24:00:00Z") < 0 && mv_parse_capture_time("2026-12-25T00:60:00Z") < 0);
        CHECK(mv_parse_capture_time("2026-12-25T00:00:60Z") > 0 && mv_parse_capture_time("2026-12-25T00:00:61Z") < 0);
        CHECK(mv_parse_capture_time("2026-12-25T00:07:14.Z") < 0 && mv_parse_capture_time("2026-12-25T00:07:14.5xZ") < 0);
        CHECK(mv_parse_capture_time("2026-12-25T00:07:14+00:00") < 0 && mv_parse_capture_time("2026-12-25T00:07:14+05:00") < 0);
        CHECK(mv_parse_capture_time("2026-12-25T00:07:14Zjunk") < 0 && mv_parse_capture_time("2026-12-25T00:07:14ZZ") < 0);
        CHECK(mv_parse_capture_time("2026-12-25") < 0 && mv_parse_capture_time("2026-12-25T00:07") < 0 && mv_parse_capture_time("2026-12-25T") < 0);
        CHECK(mv_parse_capture_time("2026-12-25t00:07:14z") < 0 && mv_parse_capture_time("2026/12/25T00:07:14Z") < 0);
        CHECK(mv_parse_capture_time("26-12-25T00:07:14Z") < 0 && mv_parse_capture_time("20261-12-25T00:07:14Z") < 0);
        CHECK(fabs(mv_parse_capture_time("2026-12-25 00:07:14.845Z") - 1798157234.845) < 0.0005);           /* a space for the T */
        CHECK(fabs(mv_parse_capture_time("2026-12-25T00:07:14.845") - 1798157234.845) < 0.0005);            /* no Z: UTC */
        CHECK(fabs(mv_parse_capture_time("2026-12-25T00:07:14.845Z  ") - 1798157234.845) < 0.0005);
        CHECK(fabs(mv_parse_capture_time("2026-12-25T00:07:14.123456789Z") - 1798157234.123456789) < 0.0000001);
        CHECK(mv_parse_capture_time("9999-12-31T23:59:59Z") > 2.53402300798e11 && mv_parse_capture_time("2038-01-19T03:14:08Z") == 2147483648.0);
        CHECK(mv_parse_capture_time("1e3") < 0 && mv_parse_capture_time("0x10") < 0 && mv_parse_capture_time("nan") < 0 && mv_parse_capture_time("inf") < 0);
        CHECK(mv_parse_capture_time("-5") < 0 && mv_parse_capture_time(".5") < 0 && mv_parse_capture_time("5.") < 0 && mv_parse_capture_time("5.5.5") < 0);
        CHECK(mv_parse_capture_time("1000.5 ") == 1000.5 && mv_parse_capture_time("1000.5x") < 0 && mv_parse_capture_time("1 000") < 0);
        CHECK(mv_parse_capture_time("123456" "789012") > 0 && mv_parse_capture_time("123456" "7890123") < 0);   /* 12 digits are a time, 13 are not */
        CHECK(mv_parse_capture_time(nullptr) < 0 && mv_parse_capture_time("   ") < 0);
        /* through the splitter: a part with the real header carries the figure, not 2026.0 */
        struct L { static void e(void*, const MvPartInfo&, size_t, bool) {} };
        static MvPartInfo seen;
        struct B { static uint8_t* b(void*, const MvPartInfo& i, size_t* cap) { seen = i; static uint8_t m[4096]; *cap = sizeof m; return m; } };
        MvSplitter sp({B::b, L::e, nullptr});
        std::string s = part(pic(100, 9), 7, "X-Capture-Time: 2026-12-25T00:07:14.845Z\r\n");
        sp.feed((const uint8_t*)s.data(), s.size());
        CHECK(fabs(seen.capture_time - 1798157234.845) < 0.0005 && seen.sequence == 7);
    }

    printf(fails ? "mv_split: %d FAILED\n" : "mv_split: all pass\n", fails);
    return fails ? 1 : 0;
}
