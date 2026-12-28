#!/usr/bin/env python3
"""
gen_mv_frame_golden_header.py -- the media lane's frame header, as Python writes and reads it, baked for the firmware test.

The camera display's lane source (cyd/src/mv_frame.cpp) reads the 28 byte header of ComposeIO spec 108
(IF-MEDIA-FRAME-HEADER).  Python's composebus.media is the other end: pack_frame writes a frame, unpack_frame reads it
by rule 1, and seq_newer is rule 3's serial arithmetic.  The oracle here is that code, and the two golden files of
python/composebus/tests/golden/media/ (the headers of the spec: sequence 1, and sequence 4294967295 with a present_at).
The firmware must read the same fields from the same bytes, refuse the same payloads, and give the same answer to
rule 3 for each pair of sequences.

REGENERATE after any change to the cases or to composebus.media:
    python3 python/scripts/gen_mv_frame_golden_header.py
(python/tests/test_wire_codes_firmware_parity.py fails if you forget.)  Driven by cyd/src/mv_frame_selftest.cpp
(env:native_mv_frame) and mv_lane_selftest.cpp (env:native_mv_lane).
"""

from __future__ import annotations

import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path[:0] = [os.path.join(REPO, "python", "composebus")]

from composebus import media  # noqa: E402

GOLDEN = os.path.join(REPO, "python", "composebus", "tests", "golden", "media")
OUT = os.path.join(REPO, "cyd", "test", "mv_frame_golden_generated.h")
JPEG = bytes((0xFF, 0xD8, 0xFF, 0xD9))
U32, U64 = 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF

# (sequence, capture_ms, present_at_ms, flags, codec bytes) of frames written with pack_frame
PACKED = [
    (0, 0, 0, 0, JPEG), (1, 1798148400000, 0, 0, JPEG), (U32, 1798148400040, 1798148400500, 0, JPEG), (U32 - 1, 1, 1, 0xFFFF, JPEG),
    (2**31, 2**40 + 5, 0, 1, b"x"), (2**31 - 1, U64, U64, 0xFFFF, b"xy"), (12345, 1700000000123, 1700000000500, 7, JPEG * 300),
    (7, 2**53 + 1, 0, 0, b"\x00" * 1000), (10, 5, 0, 0, bytes(range(256)) * 4),
]
# hand-built headers: (header_length, extra header bytes, sequence, codec bytes): header_length above 28 is read and skipped
LONG = [(29, b"\x01", 5, JPEG), (40, bytes(range(12)), 6, JPEG), (255, bytes(227), U32, JPEG), (28, b"", 8, JPEG)]
# payloads that fail rule 1 (every one of them), by name
MALFORMED = {
    "empty": b"", "one byte": b"C", "27 bytes": media.pack_frame(1, 2, 3, 4, JPEG)[:27], "28 bytes, no codec": media.pack_frame(1, 2, 3, 4, JPEG)[:28],
    "magic": b"CMEX" + media.pack_frame(1, 2, 3, 4, JPEG)[4:], "magic lower case": b"cmed" + media.pack_frame(1, 2, 3, 4, JPEG)[4:],
    "version 0": media.pack_frame(1, 2, 3, 4, JPEG)[:4] + b"\x00" + media.pack_frame(1, 2, 3, 4, JPEG)[5:],
    "version 2": media.pack_frame(1, 2, 3, 4, JPEG)[:4] + b"\x02" + media.pack_frame(1, 2, 3, 4, JPEG)[5:],
    "header_length 27": media.pack_frame(1, 2, 3, 4, JPEG)[:5] + b"\x1b" + media.pack_frame(1, 2, 3, 4, JPEG)[6:],
    "header_length 0": media.pack_frame(1, 2, 3, 4, JPEG)[:5] + b"\x00" + media.pack_frame(1, 2, 3, 4, JPEG)[6:],
    "header_length 33 of 32": media.pack_frame(1, 2, 3, 4, JPEG)[:5] + b"\x21" + media.pack_frame(1, 2, 3, 4, JPEG)[6:],
    "header_length 32 of 32": media.pack_frame(1, 2, 3, 4, JPEG)[:5] + b"\x20" + media.pack_frame(1, 2, 3, 4, JPEG)[6:],
    "header_length 255, short": media.pack_frame(1, 2, 3, 4, JPEG)[:5] + b"\xff" + media.pack_frame(1, 2, 3, 4, JPEG)[6:],
    "all zero": bytes(40), "all ones": b"\xff" * 40, "text": b"hello, this is not a frame of the media lane",
}
# (sequence, last) pairs for rule 3
PAIRS = [(1, 0), (0, 1), (5, 5), (6, 5), (4, 5), (0, U32), (U32, U32 - 1), (U32, 0), (0, 2**31), (2**31, 0), (2**31 + 1, 0), (2**31 - 1, 0),
         (2**31, 1), (2**31 + 1, 1), (10, 2**31 + 10), (10, 2**31 + 9), (10, 2**31 + 11), (U32 - 1, U32), (U32, U32 - 2), (3, U32 - 5),
         (2**31 - 1, 2**32 - 2**31), (100, 99), (99, 100), (2**31 + 5, 5), (2**31 + 4, 5), (2**31 + 6, 5), (0, 0), (U32, U32), (1, U32), (2, U32)]


def lit(b: bytes) -> str:
    """A C string of the bytes, in plain escapes."""
    out = '"'
    for c in b:
        ch = chr(c)
        if ch in '"\\':
            out += "\\" + ch
        elif 32 <= c < 127 and ch != "?":
            out += ch
        else:
            out += "\\%03o" % c
    return out + '"'


def golden_bytes(name: str) -> bytes:
    with open(os.path.join(GOLDEN, name), encoding="ascii") as f:
        return bytes(int(x, 16) for x in f.read().split())


def long_frame(hl: int, extra: bytes, seq: int, data: bytes) -> bytes:
    head = struct.pack("<4sBBIQQH", media.MAGIC, 1, hl, seq, 77, 0, 0) + extra
    assert len(head) == hl
    return head + data


def frames() -> list:
    out = [("golden 1", golden_bytes("golden-frame-1.hex")), ("golden 2", golden_bytes("golden-frame-2.hex"))]
    out += [("packed %d" % i, media.pack_frame(*p)) for i, p in enumerate(PACKED)]
    out += [("header_length %d" % hl, long_frame(hl, extra, seq, data)) for hl, extra, seq, data in LONG]
    out += [("malformed: " + name, raw) for name, raw in MALFORMED.items()]
    return out


def emit_frames(w) -> None:
    w("static const MvFrameCase kMvFrameCases[] = {")
    for label, raw in frames():
        try:
            p = media.unpack_frame(raw)
        except media.MalformedFrame:
            w("    {%s, %d, 0, 0, 0, 0, 0, 0, 0}, /* %s */" % (lit(raw), len(raw), label))
            continue
        w("    {%s, %d, 1, %dU, %dULL, %dULL, %d, %d, %d}, /* %s */" % (lit(raw), len(raw), p.sequence, p.capture_ms, p.present_at_ms, p.flags,
                                                                   p.header_length, len(p.data), label))
    w("};")
    w("static const int kMvFrameCaseCount = %d;" % len(frames()))
    w("")


def main() -> int:
    lines: list = []
    w = lines.append
    w("/*")
    w(" * mv_frame_golden_generated.h -- AUTO-GENERATED. DO NOT HAND-EDIT.")
    w(" *")
    w(" * Generated by python/scripts/gen_mv_frame_golden_header.py; the oracle is composebus.media (pack_frame,")
    w(" * unpack_frame, seq_newer) and the golden files of python/composebus/tests/golden/media/.")
    w(" */")
    w("#ifndef MV_FRAME_GOLDEN_GENERATED_H")
    w("#define MV_FRAME_GOLDEN_GENERATED_H")
    w("")
    w("#include <cstddef>")
    w("#include <cstdint>")
    w("")
    w("struct MvFrameCase {")
    w("    const char* bytes;         /* the payload, as Python wrote it */")
    w("    size_t len;")
    w("    int ok;                    /* 1: unpack_frame reads it; 0: it raises MalformedFrame (rule 1) */")
    w("    uint32_t sequence;")
    w("    uint64_t capture_ms;")
    w("    uint64_t present_at_ms;")
    w("    uint16_t flags;")
    w("    unsigned header_length;")
    w("    size_t codec_len;")
    w("};")
    w("struct MvSeqPair { uint32_t sequence, last; int newer; };")
    w("")
    emit_frames(w)
    w("static const MvSeqPair kMvSeqPairs[] = {")
    for seq, last in PAIRS:
        w("    {%dU, %dU, %d}," % (seq, last, int(media.seq_newer(seq, last))))
    w("};")
    w("static const int kMvSeqPairCount = %d;" % len(PAIRS))
    w("")
    w("#endif /* MV_FRAME_GOLDEN_GENERATED_H */")
    w("")
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print("wrote %s (%d frames, %d pairs)" % (OUT, len(frames()), len(PAIRS)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
