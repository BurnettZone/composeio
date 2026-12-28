/* mv_source.cpp -- see mv_source.h.  Pure C++, no allocation. */
#include "mv_source.h"

#include <cstring>

MvLaneSource::MvLaneSource(MvDescKeeper* keeper, MvIntake* intake, MvLaneTransport* transport, const MvSourceHost& host,
                           uint32_t no_signal_after_ms, const MvLockOps* lock)
    : _keeper(keeper), _in(intake), _t(transport), _h(host), _after(no_signal_after_ms), _lock(lock) {}

void MvLaneSource::publish() {
    MvGuard g(_lock);
    _pub_s = _s;
    _pub_f = _rx.counters();
}

MvSourceStats MvLaneSource::stats() const {
    MvGuard g(_lock);
    return _pub_s;
}

MvFrameCounters MvLaneSource::frames() const {
    MvGuard g(_lock);
    return _pub_f;
}

void MvLaneSource::snapshot(MvSourceStats& s, MvFrameCounters& f) const {
    MvGuard g(_lock);
    s = _pub_s;
    f = _pub_f;
}

void MvLaneSource::attach(const MvDescriptor& d, uint32_t now) {
    size_t limit = d.max_frame_bytes;
    if (!limit || limit > _in->capacity()) limit = _in->capacity();         /* a frame the buffers cannot hold is oversize */
    _rx.set_max_frame_bytes(limit);
    _rx.reset_order();
    _st = State::Idle;
    _last_accept = now;
    _stalled = false;
    _frame_since_connect = false;
    _holds = true;                                           /* from now on a picture of this stream may be on its way */
}

/* the stream is over (changed, withdrawn, link lost, or the task is leaving): the waiting picture goes, the one in use is
 * asked to go; the draw task's next call carries it out.  Nothing is done for a source that holds nothing, because the
 * buffers may be in use by the other source. */
void MvLaneSource::drop_stream() {
    if (!_holds) return;
    _holds = false;
    _in->drop_all();
}

/* ---- one message ---- */
void MvLaneSource::begin_message(size_t total) {
    _total = total;
    _got = 0;
    _hdr_have = 0;
    _written = 0;
    _buf = nullptr;
    if (total < kMvFrameHeaderMin) {                         /* shorter than a header: decided now, and the rest is drained */
        _rx.head(_hdr, 0, total, nullptr, nullptr);
        _st = State::Drain;
        return;
    }
    _st = State::Head;
}

/* a message that was begun and is not whole: nothing is stored from it */
void MvLaneSource::abandon() {
    if (_st == State::SkipHeader || _st == State::Body) _in->abort();
    if (_st == State::Head || _st == State::SkipHeader || _st == State::Body) _rx.broken();
    _st = State::Idle;
    _buf = nullptr;
}

void MvLaneSource::finish_frame() {
    MvFrameInfo info;
    info.sequence = (int64_t)_fh.sequence;                   /* 64 bits: 4294967295 is a sequence, not "none" */
    info.capture_time = (double)_fh.capture_ms / 1000.0;     /* exact in a double; present_at_ms is not acted on */
    info.arrived_ms = _h.now_ms(_h.user);
    const bool jpeg = _codec_len >= 4 && _buf[0] == 0xFF && _buf[1] == 0xD8 && _buf[_codec_len - 2] == 0xFF && _buf[_codec_len - 1] == 0xD9;
    _in->end(info, _codec_len, jpeg);
    if (jpeg) {
        _rx.complete(_fh);
        _last_accept = info.arrived_ms;
        _stalled = false;
        _frame_since_connect = true;
    } else {
        _rx.broken();                                        /* not a picture: counted as malformed, never accepted */
    }
    _st = State::Idle;
    _buf = nullptr;
}

void MvLaneSource::feed(const uint8_t* p, size_t n) {
    while (n) {
        switch (_st) {
        case State::Head: {
            const size_t take = n < kMvFrameHeaderMin - _hdr_have ? n : kMvFrameHeaderMin - _hdr_have;
            memcpy(_hdr + _hdr_have, p, take);
            _hdr_have += take; p += take; n -= take; _got += take;
            if (_hdr_have < kMvFrameHeaderMin) break;
            if (_rx.head(_hdr, kMvFrameHeaderMin, _total, &_fh, &_off) != MvFrameVerdict::Ok) { _st = State::Drain; break; }
            size_t cap = 0;
            _buf = _in->begin(&cap);
            _codec_len = _total - _off;
            _skip_left = _off - kMvFrameHeaderMin;
            _st = _skip_left ? State::SkipHeader : State::Body;
            break;
        }
        case State::SkipHeader: {
            const size_t take = n < _skip_left ? n : _skip_left;
            _skip_left -= take; p += take; n -= take; _got += take;
            if (!_skip_left) _st = State::Body;
            break;
        }
        case State::Body: {
            const size_t take = n < _codec_len - _written ? n : _codec_len - _written;
            memcpy(_buf + _written, p, take);                /* straight into the picture buffer */
            _written += take; p += take; n -= take; _got += take;
            if (_written == _codec_len) finish_frame();
            break;
        }
        default:                                             /* Drain, or Idle: nothing more is wanted of this message */
            _got += n;
            n = 0;
            break;
        }
    }
}

void MvLaneSource::on_data(const uint8_t* chunk, size_t len, size_t offset, size_t total) {
    if (offset == 0) {
        abandon();                                           /* the one before was cut */
        begin_message(total);
    } else if (_st == State::Idle || offset != _got || total != _total) {
        ++_s.out_of_place;                                   /* a fragment of a message we lost, or in the wrong place */
        abandon();
        publish();
        return;
    }
    feed(chunk, len);
    if (_got >= _total && _st != State::Idle) abandon();     /* all of it arrived and no frame came out of it: cut short */
    publish();
}

void MvLaneSource::end_of_connection() {
    abandon();
    _rx.reset_order();
    publish();
}

void MvLaneSource::tick(uint32_t now) {
    if (_stalled || (int32_t)(now - _last_accept) < (int32_t)_after) return;
    _rx.reset_order();                                       /* a silence is not an end: the first frame after it is newer */
    _stalled = true;
    ++_s.stalls;
    publish();
}

/* ---- the task ---- */
bool MvLaneSource::wait(uint32_t ms, uint32_t gen) {
    uint32_t left = ms;
    while (left && !_stop) {
        beat();
        if (_keeper->generation() != gen || !_h.link_up(_h.user)) return false;
        const uint32_t slice = left > 50 ? 50 : left;
        _h.sleep_ms(_h.user, slice);
        left -= slice;
    }
    beat();
    return !_stop && _keeper->generation() == gen && _h.link_up(_h.user);
}

void MvLaneSource::run() {
    while (!_stop) {
        beat();
        MvDescriptor d;
        uint32_t gen = 0;
        if (!_keeper->snapshot(d, gen) || !_keeper->running() || d.kind != MvKind::Bus || !_h.link_up(_h.user)) {
            drop_stream();                                   /* no stream of ours any more (a no-op if we never held one) */
            _h.sleep_ms(_h.user, 20);                        /* nothing for this source to do */
            continue;
        }
        if (_holds && gen != _hold_gen) drop_stream();       /* the description changed since the last stream: not ours to show */
        attach(d, _h.now_ms(_h.user));
        _hold_gen = gen;
        if (!_t->open(d.lane, d.variant)) {
            ++_s.connect_fail;
            _s.last_delay_ms = _backoff.next_ms();
            publish();
            if (!wait(_s.last_delay_ms, gen)) drop_stream(); /* a change during the wait: the old stream's pictures go */
            continue;
        }
        ++_s.connects;
        publish();
        bool ended = false;
        while (!_stop && _keeper->generation() == gen && _h.link_up(_h.user)) {
            beat();
            if (!_t->pump(*this, 50)) { ended = true; break; }
            tick(_h.now_ms(_h.user));
            if (_frame_since_connect) _backoff.reset();
        }
        _t->close();
        end_of_connection();
        if (ended && !_stop && _keeper->generation() == gen && _h.link_up(_h.user)) {
            ++_s.ended;
            _s.last_delay_ms = _backoff.next_ms();
            publish();
            if (!wait(_s.last_delay_ms, gen)) drop_stream(); /* a change during the wait: the old stream's pictures go */
        } else if (!_stop) {
            ++_s.switches;                                   /* the description or the link changed: nothing of this stream stays */
            publish();
            drop_stream();
        }
    }
    drop_stream();                                           /* stop(): nothing of the stream is left behind */
}
