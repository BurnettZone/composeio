/*
 * mv_split.cpp -- see mv_split.h.  Pure C++, no allocation.
 */
#include "mv_split.h"

#include <cstdint>
#include <cstring>
#include <strings.h>

void MvSplitter::reset_state() {
    _st = St::Boundary;
    _ll = 0;
    _line_over = false;
    _info = MvPartInfo();
    _have_len = false;
    _len_bad = false;
    _buf = nullptr;
    _cap = 0;
    _got = 0;
    _skip_left = 0;
    _head[0] = _head[1] = 0;
    _tail[0] = _tail[1] = 0;
}

void MvSplitter::reset() {
    if (_st == St::Body || _st == St::Skip) {
        _c.cut++;
        /* a body that was being written is thrown away: tell the sink */
        if (_st == St::Body && _buf) _sink.end(_sink.user, _info, _got, false);
    }
    reset_state();
}

static bool starts_with_boundary(const char* l) { return l[0] == '-' && l[1] == '-'; }

/* Plain decimal digits after optional blanks, then blanks to the end: the value, at most `max`.  Nothing else is a number
 * (no sign, no "12abc", no hexadecimal). */
static bool read_digits(const char* p, uint64_t* out, uint64_t max) {
    while (*p == ' ' || *p == '\t') ++p;
    if (*p < '0' || *p > '9') return false;
    uint64_t v = 0;
    for (; *p >= '0' && *p <= '9'; ++p) {
        v = v * 10 + (uint64_t)(*p - '0');
        if (v > max) return false;
    }
    while (*p == ' ' || *p == '\t') ++p;
    if (*p) return false;
    *out = v;
    return true;
}

void MvSplitter::finish_headers() {
    if (!_have_len || _info.length == 0 || _info.length > kMvMaxPartBytes) {
        _c.header++;
        _st = St::Boundary;
        return;
    }
    size_t cap = 0;
    if (_info.length > _sink.max_len) {
        _c.oversize++;
        _buf = nullptr;
        _skip_left = _info.length;
        _st = St::Skip;
        return;
    }
    _buf = _sink.begin ? _sink.begin(_sink.user, _info, &cap) : nullptr;
    _cap = cap;
    _got = 0;
    _head[0] = _head[1] = 0;
    _tail[0] = _tail[1] = 0;
    if (!_buf || _info.length > cap) {
        /* too big for the buffer on offer (or no buffer): skip it by length */
        _c.oversize++;
        _buf = nullptr;
        _skip_left = _info.length;
        _st = St::Skip;
        return;
    }
    _st = St::Body;
}

void MvSplitter::finish_body() {
    const bool ok = _info.length >= 4 && _head[0] == 0xFF && _head[1] == 0xD8 &&
                    _tail[0] == 0xFF && _tail[1] == 0xD9;
    _sink.end(_sink.user, _info, _info.length, ok);
    if (ok) {
        _c.pictures++;
        _c.bytes += _info.length;
    } else {
        _c.broken++;
    }
    _buf = nullptr;
    _st = St::Trailer;
}

void MvSplitter::on_line() {
    /* _line[0.._ll) with CR already stripped */
    _line[_ll] = '\0';
    switch (_st) {
    case St::Boundary:
        if (_ll == 0) return;                       /* the CRLF after a body */
        if (starts_with_boundary(_line)) {
            _info = MvPartInfo();
            _have_len = false;
            _len_bad = false;
            _st = St::Headers;
        } else {
            _c.header++;                            /* garbage between parts: resync on the next boundary */
        }
        return;
    case St::Trailer:
        if (_ll == 0) { _st = St::Boundary; return; }
        if (starts_with_boundary(_line)) {          /* server sent no CRLF after the body */
            _info = MvPartInfo();
            _have_len = false;
            _len_bad = false;
            _st = St::Headers;
        } else {
            _c.header++;
            _st = St::Boundary;
        }
        return;
    case St::Headers:
        if (_ll == 0) { finish_headers(); return; }
        if (starts_with_boundary(_line)) {          /* a boundary where a header was due: the part before it was cut */
            _c.header++;
            _info = MvPartInfo();
            _have_len = false;
            _len_bad = false;
            return;
        }
        if (!strncasecmp(_line, "Content-Length:", 15)) {
            uint64_t v;
            if (!read_digits(_line + 15, &v, kMvMaxPartBytes) || (_have_len && _info.length != (size_t)v)) {
                _have_len = false;                       /* not plain digits, too large, or two values */
                _info.length = 0;
                _len_bad = true;
                return;
            }
            if (!_len_bad) { _info.length = (size_t)v; _have_len = true; }
        } else if (!strncasecmp(_line, "X-Sequence:", 11)) {
            uint64_t v;
            _info.sequence = read_digits(_line + 11, &v, (uint64_t)INT64_MAX) ? (int64_t)v : -1;
        } else if (!strncasecmp(_line, "X-Capture-Time:", 15)) {
            _info.capture_time = mv_parse_capture_time(_line + 15);
        }
        return;
    default:
        return;
    }
}

/* n digits at p as a number; false if there are fewer than n digits */
static bool fixed_digits(const char* p, int n, int* out) {
    int v = 0;
    for (int i = 0; i < n; ++i) {
        if (p[i] < '0' || p[i] > '9') return false;
        v = v * 10 + (p[i] - '0');
    }
    *out = v;
    return true;
}

static bool leap_year(int y) { return (y % 4 == 0 && y % 100 != 0) || y % 400 == 0; }

/* the fraction ".ddd" at *p (one digit or more); false if it is cut */
static bool read_fraction(const char** p, double* frac) {
    ++*p;
    if (**p < '0' || **p > '9') return false;
    double scale = 0.1;
    for (; **p >= '0' && **p <= '9'; ++*p, scale /= 10) *frac += (**p - '0') * scale;
    return true;
}

static bool only_blanks(const char* p) {
    while (*p == ' ' || *p == '\t') ++p;
    return *p == '\0';
}

/* 2026-12-25T00:07:14[.fff][Z] */
static double parse_iso(const char* t) {
    int Y, M, D, h, m, sec;
    if (!fixed_digits(t, 4, &Y) || t[4] != '-' || !fixed_digits(t + 5, 2, &M) || t[7] != '-' || !fixed_digits(t + 8, 2, &D)) return -1.0;
    if ((t[10] != 'T' && t[10] != ' ') || !fixed_digits(t + 11, 2, &h) || t[13] != ':' || !fixed_digits(t + 14, 2, &m) ||
        t[16] != ':' || !fixed_digits(t + 17, 2, &sec)) return -1.0;
    static const int kDays[] = {31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31};
    if (Y < 1970 || M < 1 || M > 12 || D < 1 || D > kDays[M - 1] + (M == 2 && leap_year(Y) ? 1 : 0) || h > 23 || m > 59 || sec > 60) return -1.0;
    const char* q = t + 19;
    double frac = 0.0;
    if (*q == '.' && !read_fraction(&q, &frac)) return -1.0;
    if (*q == 'Z') ++q;
    if (!only_blanks(q)) return -1.0;
    /* days since 1970 (proleptic Gregorian, civil-from-days inverse) */
    const int y = M <= 2 ? Y - 1 : Y;
    const int era = y / 400;
    const int yoe = y - era * 400;
    const int doy = (153 * (M + (M > 2 ? -3 : 9)) + 2) / 5 + D - 1;
    const int doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    const long long days = (long long)era * 146097 + doe - 719468;
    return (double)(((days * 24 + h) * 60 + m) * 60 + sec) + frac;
}

/* digits and an optional fraction */
static double parse_plain_seconds(const char* t) {
    uint64_t whole = 0;
    int digits = 0;
    for (; *t >= '0' && *t <= '9'; ++t, ++digits) {
        if (digits >= 12) return -1.0;                           /* beyond any year */
        whole = whole * 10 + (uint64_t)(*t - '0');
    }
    double frac = 0.0;
    if (*t == '.' && !read_fraction(&t, &frac)) return -1.0;
    return only_blanks(t) ? (double)whole + frac : -1.0;
}

double mv_parse_capture_time(const char* t) {
    if (!t) return -1.0;
    while (*t == ' ' || *t == '\t') ++t;
    if (*t < '0' || *t > '9') return -1.0;
    int digits = 0;
    while (t[digits] >= '0' && t[digits] <= '9') ++digits;
    return digits == 4 && t[4] == '-' ? parse_iso(t) : parse_plain_seconds(t);
}

void MvSplitter::feed(const uint8_t* d, size_t n) {
    size_t i = 0;
    while (i < n) {
        switch (_st) {
        case St::Body: {
            const size_t want = _info.length - _got;
            size_t take = n - i;
            if (take > want) take = want;
            memcpy(_buf + _got, d + i, take);
            for (size_t k = 0; k < take && _got + k < 2; ++k) _head[_got + k] = d[i + k];   /* the first two bytes: SOI */
            if (take >= 2) { _tail[0] = d[i + take - 2]; _tail[1] = d[i + take - 1]; }
            else if (take == 1) { _tail[0] = _tail[1]; _tail[1] = d[i]; }
            _got += take;
            i += take;
            if (_got == _info.length) finish_body();
            break;
        }
        case St::Skip: {
            size_t take = n - i;
            if (take > _skip_left) take = _skip_left;
            _skip_left -= take;
            i += take;
            if (_skip_left == 0) _st = St::Trailer;
            break;
        }
        default: {
            const uint8_t c = d[i++];
            if (c == '\n') {
                if (_line_over) {
                    /* a line longer than the buffer: in a header block it is an error, elsewhere noise */
                    if (_st == St::Headers) { _c.header++; _st = St::Boundary; }
                    else if (_st == St::Boundary) _c.header++;
                    _line_over = false;
                    _ll = 0;
                } else {
                    if (_ll && _line[_ll - 1] == '\r') --_ll;
                    on_line();
                    _ll = 0;
                }
            } else if (!_line_over) {
                if (_ll < kMvHeaderLine - 1) _line[_ll++] = (char)c;
                else _line_over = true;
            }
            break;
        }
        }
    }
}
