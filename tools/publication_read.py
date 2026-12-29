#!/usr/bin/env python3
"""The READING half of the publication scan: what a merge or a tree publishes, as text that a rule can be matched against.

Shared code: it needs git and Python's standard library (3.12 or later) and nothing else, and it names no project. The
scanning half is publication_scan.py; a project calls that one with its own terms.

FROM BYTES (no file is read, no program run):
    kind_of(data)            -> the name of the content's kind, or Unreadable for a kind that is refused
    texts(data)              -> [(label, text)]: every decoding of the bytes, plain UTF-8 first
    without_pixels(data)     -> a PNG without the bodies of its pixel chunks: what its text is read from
    members(data, kind, b)   -> [(label, bytes)]: what the content holds packed (zip, gzip, bzip2, xz, zlib, tar, WOFF, PNG)
    other_forms(lines)       -> [(line number, text)]: the NFC, NFKC and invisible-characters-removed forms that differ
    joined(lines)            -> [(line number, text)]: each line with the start of the next (a term that wraps over a line end)
    object_readings(raw, ..) -> a commit or tag object in each of its decodings, every line of it with the name of its place
FROM A REPOSITORY (class Git and the functions after it): the commits of a range, the entries each one adds or changes
against each parent, and the objects themselves by their ids. No patch is parsed. `git diff-tree --raw -z` names the entries,
`git ls-tree` of both trees must give the same answer, `git cat-file --batch` gives the bytes and `--batch-check` their sizes.

THE RULE: NOTHING TAKES THE PLACE OF WHAT STANDS THERE. Every reading, form and join is matched beside the text itself. There
is one exception, the random bytes of a proven signature (signature_lines): only what its structure proves random at its exact
length. Bytes that can be read two ways are read both ways, and
packed content is unpacked to its last byte or refused.
WHAT IS READ. Text: UTF-8 with replacement, always; UTF-16 and UTF-32 with a byte-order mark; latin-1 when the bytes are not UTF-8.
Content with a zero byte also: its runs of characters as latin-1, and as UTF-16 and UTF-32 at any offset (letters below U+0600 and
general punctuation), and the whole of it as UTF-16 when it reads as text. A line ends at every character that ends one for some
program (str.splitlines). Packed content is unpacked, at most MAX_DEPTH levels deep and Budget.limit bytes in all, also where a
packed stream or a PNG begins inside a picture, a font or a sound; what a chance mark finds there is read as Runs, never as a file.
A commit or a tag is read whole, by each `encoding` header too.
WHAT IS REFUSED (Unreadable or Refused, never a pass): packed content that cannot be unpacked to its end, has more bytes after it,
is encrypted, is over the limit or nests deeper; a format known to hold packed text that cannot be unpacked here (REFUSED_MAGIC,
PDF); content that is no text (a zero byte, or other control characters) and whose format is not known; an encoding Python does
not know; a shallow or partial clone, a grafts file; an empty folder; an entry named `.`, `..` or empty, or an absolute path; a git
that does not answer in time, answers two ways, or gives fewer objects than it was asked for.
WHAT GIT IS TOLD: GIT_NO_REPLACE_OBJECTS=1, no configuration of the machine or the user, no GIT_* variable of the caller. No
textconv, external diff or filter can act, because no difference of contents is asked for and cat-file reads raw.
WHAT IS NOT READ is listed where the scan is documented for people; a reading that is given up here belongs into that list. Of a
proven OpenPGP or SSH signature that is: the base64 letters, the signature value (a legacy EdDSA number only up to 32 bytes, an SSH
ECDSA value only for a known curve and up to its size), the hash prefix, a salt, and a time, flag, key id or fingerprint of the exact
length of its kind, and an SSH key's numbers when the key parses exactly as a plain public key. Everything else is read, and so is the joined text of the fields that are (see signature_lines).
"""
from __future__ import annotations

import base64
import binascii
import bz2
import codecs
import collections
import io
import lzma
import os
import pathlib
import re
import subprocess
import tarfile
import unicodedata
import zipfile
import zlib

MAX_DEPTH = 3
LIMIT = 200 * 1024 * 1024
PDF_LINE = re.compile(rb"(?:\A|[\r\n])(?:\xef\xbb\xbf)?[\s\0]*%PDF-")
CHUNK = 1 << 20
# characters that a reader does not see and that would split a term: soft hyphen, zero-width and direction marks, variation selectors, fillers
INVISIBLE = re.compile("[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff"
                       "\uffa0\ufff9-\ufffb\U000e0000-\U000e0fff]")
TYPED = {0x2010: "-", 0x2011: "-", 0x2018: "'", 0x2019: "'"}        # what a typesetter writes for the hyphen and the apostrophe of a keyboard
# what starts a line without being part of its words: comment marks, quote marks, list and quotation marks, a diff's plus
LEAD_MARKS = re.compile(r"""^(?:\s|\#|//+|/\*+|\*+/?|-+|;|%|>|\||<!--|"|'|`|\+|\\|REM\s)*""")
TAIL_MARKS = ("\"'`\\+", "*/", "-->")        # what ends a line without being part of its words: these characters and these two marks
LINE_COMMENT = re.compile(r"\s*(?:\#|//|;|%|--\s|REM\s)")
HYPHENS = "-\u2010\u2011"                     # a word divided at a line end by a hyphen of its own is also read without it
JOINERS = HYPHENS + "/._\u00ad\u200b"         # a word may go on after one of these on the next line, without a space
LIST_ITEM = re.compile(r"\s*(?:[-*+]|[0-9]+\.)\s")           # what begins a new item of a list: `- `, `* `, `+ `, `1. `
SIDE = 400                                  # characters of each of two joined lines that are kept
NOT_TEXT = re.compile(r"[\x00-\x08\x0e-\x1f\x7f-\x84\x86-\x9f]+")                           # in latin-1: what separates two runs of characters
ODD_CONTROLS = re.compile(rb"[\x00-\x08\x0e-\x1a\x1c-\x1f\x7f]")                            # no text of one byte a letter holds one of these
WIDE = r"\t-\r\x20-\x7e\x85\xa0-\u05ff\u2010-\u2029\u2030-\u205e"                           # characters looked for as UTF-16 inside other content
UTF16_RUN = re.compile(f"[{WIDE}]{{2,}}")
UTF32_RUN = re.compile(f"[{WIDE}](?:\0[{WIDE}])+")                                          # UTF-32, as it looks when it is read as UTF-16
BOMS = ((b"\xff\xfe\x00\x00", "utf-32"), (b"\x00\x00\xfe\xff", "utf-32"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16"),
        (b"\xef\xbb\xbf", "utf-8-sig"))
PNG = b"\x89PNG\r\n\x1a\n"
# content with a zero byte that is accepted: (kind, test). Their pixels, sound and outlines are not read; their text fields are.
KNOWN_BINARY = (
    ("jpeg", lambda d: d.startswith(b"\xff\xd8\xff")),
    ("gif", lambda d: d[:6] in (b"GIF87a", b"GIF89a")),
    ("bmp", lambda d: d.startswith(b"BM") and len(d) >= 26),
    ("ico", lambda d: d[:4] in (b"\x00\x00\x01\x00", b"\x00\x00\x02\x00")),
    ("tiff", lambda d: d[:4] in (b"II*\x00", b"MM\x00*")),
    ("riff (webp, wav, avi)", lambda d: d.startswith(b"RIFF")),
    ("mp4 or mov", lambda d: d[4:8] == b"ftyp"),
    ("ogg", lambda d: d.startswith(b"OggS")),
    ("flac", lambda d: d.startswith(b"fLaC")),
    ("mp3", lambda d: d.startswith(b"ID3") or d[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")),
    ("truetype or opentype font", lambda d: d[:4] in (b"\x00\x01\x00\x00", b"OTTO", b"ttcf", b"true")),
    ("colour profile", lambda d: d[36:40] == b"acsp"),
    ("appledouble", lambda d: d.startswith(b"\x00\x05\x16\x07")),          # the `._name` files that a Mac puts beside a file in an archive
    ("tar extended header", lambda d: is_pax(d)),                       # pax records whose values (attributes) are bytes
)
RUNS = "runs of characters"
# formats that hold packed or encoded text which the standard library cannot unpack: refused wherever they stand
REFUSED_MAGIC = ((b"7z\xbc\xaf\x27\x1c", "7z"), (b"Rar!", "rar"), (b"\x28\xb5\x2f\xfd", "zstd"), (b"\x04\x22\x4d\x18", "lz4"),
                 (b"wOF2", "woff2"), (b"\x1f\x9d", "compress (.Z)"), (b"MSCF", "cab"), (b"!<arch>\n", "ar"),
                 (b"LZIP", "lzip"), (b"xar!", "xar"))


class Unreadable(Exception):
    """Content that cannot be vouched for. The text names the reason and never a path or a line of the content."""


class OverLimit(Unreadable):
    """More packed content than one run unpacks."""


class Runs(bytes):
    """Bytes that are read as runs of characters and never as a file of a kind: what a chance mark found inside a picture, a font
    or an archive's member, and the body of a PNG chunk of a kind that is not known. Packed content in them is still looked for."""


class Budget:
    """The bytes that one run may still unpack, all objects together."""

    def __init__(self, limit=LIMIT):
        self.limit = limit
        self.left = limit

    def take(self, n):
        self.left -= n
        if self.left < 0:
            raise OverLimit(f"packed content is over the limit of {self.limit >> 20} MiB that one run unpacks")


# ---- lines --------------------------------------------------------------------------------------------------------------

def split_lines(text):
    """-> the lines of `text`. CR LF is one line end; LF, CR, VT, FF, FS, GS, RS, U+0085, U+2028 and U+2029 each end a line."""
    return text.splitlines()


def forms_of(line):
    """-> the other spellings of one line that a reader takes for the same text, without the line itself."""
    out = []
    bare = INVISIBLE.sub("", line)
    for cand in (unicodedata.normalize("NFC", line), unicodedata.normalize("NFKC", line), bare, unicodedata.normalize("NFC", bare),
                 unicodedata.normalize("NFKC", bare.translate(TYPED))):
        if cand != line and cand not in out:
            out.append(cand)
    return out


def other_forms(lines):
    """-> [(line number, text)] for every line that reads differently in NFC, in NFKC or without its invisible characters."""
    out = []
    for n, line in enumerate(lines, 1):
        if not line.isascii():
            out += [(n, cand) for cand in forms_of(line)]
    return out


def _without_end_marks(text):
    """The text without the spaces, quotation marks and comment ends that stand at its end."""
    while True:
        cut = text.rstrip().rstrip(TAIL_MARKS[0])
        for mark in TAIL_MARKS[1:]:
            cut = cut.removesuffix(mark)
        if cut == text:
            return cut
        text = cut


def _same_kind(first, second):
    """True when `second` can go on with the sentence of `first`: it is marked the same way (both comment lines, say) or not at all, a
    string ends in the first and a string begins in the second, or the first ends in a backslash."""
    if LIST_ITEM.match(second):
        return False
    end = first.rstrip()
    quote = end.rstrip("\\+ \t")[-1:]
    ours, theirs = (LEAD_MARKS.match(x).group().strip("/ \t") for x in (first, second))
    if quote in ('"', "'", "`"):
        return theirs.endswith(quote)
    return end.endswith("\\") or (theirs in ("", ours) and theirs not in ("-", "+"))             # a lone - or + begins a new list item


def join_tight(first, second, same_kind=True):
    """-> the two texts as one word that went on over the line end (`glimmer-` / `pond`, `host.` / `example`), or None where they
    do not read as one: a hyphen that stands alone; a name that begins with an at sign (a decorator, a mention) after anything but
    a slash; a dot that ends a sentence, with a capital letter or a line of another kind after it. After a dot, an address keeps
    only the part before its at sign: `the end.` / `who@example` is no address of a longer name."""
    if first[-1] not in JOINERS or len(first) < 2 or first[-2].isspace() or (second[0] == "@" and first[-1] != "/"):
        return None
    if first[-1] == ".":
        if second[0].isupper() or not same_kind:
            return None
        if "@" in second.split(None, 1)[0]:
            second = second.partition("@")[0]
    return first + second


def without_hyphen(first, second):
    """-> the two texts as one word without the hyphen that ends the first (`zorb-` / `lax` is also `zorblax`), or None."""
    if not first or not second or first[-1] not in HYPHENS or join_tight(first, second) is None:
        return None
    return first[:-1] + second


def join_two(first, second):
    """-> the ways two adjacent lines read as one: joined by one space, as they are and without the marks between them, and
    without the space where the first one ends in one of JOINERS (never from a line comment to a line that is none)."""
    a, b = first.rstrip()[-SIDE:], second.strip()
    if not a or not b:
        return []
    pairs = [(a, b[:SIDE]), (_without_end_marks(first)[-SIDE:], LEAD_MARKS.sub("", b)[:SIDE])]
    pairs = [(x, y) for x, y in pairs if x and y]
    out = [x + " " + y for x, y in pairs]
    if any(x[-1] in JOINERS for x, _y in pairs) and (LINE_COMMENT.match(second) or not LINE_COMMENT.match(first)):
        same = _same_kind(first, second)
        out += [join_tight(x, y, same) for x, y in pairs] + [without_hyphen(x, y) for x, y in pairs]
    return list(dict.fromkeys(text for text in out if text))


def joined(lines):
    """-> [(line number of the first line, text)]: each line joined with the next one, so a term of several words that wraps
    over a line end is one line (join_two says how)."""
    out = []
    for n in range(len(lines) - 1):
        for text in join_two(lines[n], lines[n + 1]):
            out.append((n + 1, text))
            if not text.isascii():
                out += [(n + 1, cand) for cand in forms_of(text)]
    return out


# ---- decodings ------------------------------------------------------------------------------------------------------------

def decode_strict(data, codec):
    try:
        return data.decode(codec)
    except (UnicodeError, ValueError):
        return None


def bom_text(data):
    """-> (codec, text) when the bytes start with a byte-order mark and decode under it; else None."""
    for mark, codec in BOMS:
        if data.startswith(mark):
            text = decode_strict(data, codec)
            if text is not None:
                return codec, text
    return None


def reads_as_text(text):
    """True when at most one character in 50 is a control character, an unassigned one or one for private use."""
    counts = collections.Counter(text)
    odd = sum(n for c, n in counts.items() if unicodedata.category(c) in ("Cc", "Cn", "Co") and c not in "\t\n\v\f\r\x1b\x1c\x1d\x1e\x85")
    return odd * 50 <= len(text)


def whole_utf16(data):
    """-> (label, text) when ALL of the bytes are UTF-16 without a mark and read as text; else None."""
    if len(data) < 4 or len(data) % 2:
        return None
    for codec in ("utf-16-le", "utf-16-be"):
        text = decode_strict(data, codec)
        if text is not None and reads_as_text(text):
            return f"as {codec}", text
    return None


def wide_runs(data):
    """-> [(label, text)]: the runs of characters that stand in the bytes as UTF-16 or UTF-32, at any offset. Each run is followed by
    an empty line, so that two runs are never joined with each other; the line ends inside a run are kept."""
    out = []
    for label, codec in (("little endian", "utf-16-le"), ("big endian", "utf-16-be")):
        texts = [data[k:].decode(codec, errors="replace") for k in (0, 1)]
        for wide, rx in (("UTF-16", UTF16_RUN), ("UTF-32", UTF32_RUN)):
            found = [m.replace("\0", "") for text in texts for m in rx.findall(text)]
            if found:
                out.append((f"runs of characters, {wide} {label}", "\n\n".join(found)))
    return out


def readings(data):
    """-> [(label, text)]: every decoding of the bytes other than plain UTF-8 (which is the object itself, as the guard reads it).
    No reading takes the place of another one: bytes that may be read two ways are read both ways."""
    out, marked = [], bom_text(data)
    if marked:
        out.append((f"as {marked[0]}", marked[1]))
    if b"\0" in data:
        out.append(("runs of characters, latin-1", NOT_TEXT.sub("\n\n", data.decode("latin-1"))))
        whole = whole_utf16(data)
        return out + wide_runs(data) + ([whole] if whole else [])
    return out + ([("as latin-1", data.decode("latin-1"))] if decode_strict(data, "utf-8") is None else [])


def texts(data):
    """-> [(label, text)]: every reading of the bytes, plain UTF-8 first (a byte that is not UTF-8 is a replacement mark there)."""
    return [("", data.decode("utf-8", errors="replace"))] + readings(data)


def is_text(data):
    """True for bytes that are text as a whole: UTF-8, or UTF-16 or UTF-32 that reads as text, or another encoding of one byte a
    letter (no zero byte and none of the control characters that a text does not hold). UTF-16 without a mark also needs one ASCII
    character in four: a short packed stream, two bytes a letter, reads as Chinese now and then."""
    if b"\0" not in data and decode_strict(data, "utf-8") is not None:
        return True
    marked, whole = bom_text(data), whole_utf16(data)
    if marked and reads_as_text(marked[1]):
        return True
    return bool(whole and sum(c.isascii() for c in whole[1]) * 4 >= len(whole[1])) or not ODD_CONTROLS.search(data)


# ---- kinds ----------------------------------------------------------------------------------------------------------------

def is_bzip2(data):
    return data[:3] == b"BZh" and data[3:4].isdigit() and data[4:10] in (b"1AY&SY", b"\x17\x72\x45\x38\x50\x90")


def is_tar(data):
    """True for the mark of a tar, and for an older tar without it whose first header has the right checksum."""
    if data[257:262] == b"ustar":
        return True
    try:
        return b"\0" in data[:512] and bool(tarfile.TarInfo.frombuf(data[:512], "utf-8", "surrogateescape"))
    except (tarfile.TarError, ValueError):
        return False


def is_zlib(data):
    """True for the usual marks of zlib before bytes that are not UTF-8 (the fourth one, `x^`, could begin a text)."""
    return data[:2] in (b"\x78\x01", b"\x78\x9c", b"\x78\xda") and decode_strict(data, "utf-8") is None


PAX_RECORD = re.compile(rb"([1-9][0-9]{0,8}) [^=\n]+=")


def is_pax(data):
    """True for the records of a tar's extended header from the first byte to the last: `<length> <key>=<value>\\n`, each as long
    as its own length says."""
    pos = 0
    while pos < len(data):
        m = PAX_RECORD.match(data, pos)
        if not m:
            return False
        end = pos + int(m.group(1))
        if end <= m.end() or data[end - 1:end] != b"\n":
            return False
        pos = end
    return pos > 0


def is_pdf(data):
    """True for a PDF: readers take one whose first line stands within the first KiB, behind blanks or other bytes."""
    if PDF_LINE.search(data[:1100]):
        return True
    return decode_strict(data, "utf-8") is None and b"%PDF-" in data[:1100]


def packed_kind(data):
    """-> the name of the packed format of the bytes (one that members() unpacks), or None."""
    tests = (("gzip", data[:3] == b"\x1f\x8b\x08"), ("bzip2", is_bzip2(data)), ("xz", data[:6] == b"\xfd7zXZ\x00"),
             ("woff", data[:4] == b"wOFF"), ("tar", is_tar(data)),
             ("zip", data[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08") or zipfile.is_zipfile(io.BytesIO(data))),
             ("png", data.startswith(PNG)), ("zlib", is_zlib(data)))
    return next((name for name, hit in tests if hit), None)


def kind_of(data):
    """-> the kind of the content, by its first bytes. Raises Unreadable for a format that is refused: one known to hold
    packed text that cannot be unpacked here, and content that is no text and whose format is not known. Runs are runs."""
    if isinstance(data, Runs):
        return RUNS
    for magic, name in REFUSED_MAGIC:
        if data.startswith(magic):
            raise Unreadable(f"its format ({name}) is one this check cannot read")
    if is_pdf(data):
        raise Unreadable("its format (pdf) is one this check cannot read")
    packed = packed_kind(data)
    if packed:
        return packed
    if is_text(data):
        return "text"
    for name, test in KNOWN_BINARY:
        if test(data):
            return name
    holds = "a zero byte" if b"\0" in data else "control characters that no text holds"
    raise Unreadable(f"it holds {holds} and its format is not one this check knows")


# ---- unpacking ------------------------------------------------------------------------------------------------------------

def _drain(step, data, budget):
    """Run one decompressor over `data` in capped pieces -> (bytes out, bytes of `data` left unused)."""
    out, d = [], step()
    piece = d.decompress(data, CHUNK)
    while True:
        budget.take(len(piece))
        out.append(piece)
        if d.eof:
            return b"".join(out), d.unused_data
        if not piece and (getattr(d, "needs_input", True) and not getattr(d, "unconsumed_tail", b"")):
            raise Unreadable("packed content ends before its stream does")
        piece = d.decompress(getattr(d, "unconsumed_tail", b""), CHUNK)


def _only(step, data, budget):
    """-> what the one stream that is ALL of `data` holds. Bytes after its end are a refusal."""
    out, rest = _drain(step, data, budget)
    if rest:
        raise Unreadable("there are more bytes after the end of packed content")
    return out


def _streams(label, step, starts, data, budget):
    """-> [(label, bytes)] for every stream that stands one after another in `data` (gzip, bzip2 and xz files may hold several):
    all of them as one text, and with more than one also each by itself. Anything else after a stream but zeros is a refusal."""
    out, rest = [], data
    while starts(rest):
        piece, rest = _drain(step, rest, budget)
        out.append(piece)
        rest = rest.lstrip(b"\0")
    if rest:
        raise Unreadable("there are more bytes after the end of packed content")
    each = [(f"{label}, stream {k}", piece) for k, piece in enumerate(out, 1)] if len(out) > 1 else []
    return [(label, b"".join(out))] + each


def _no_gaps(data, start, spans):
    """Refuse an archive in which bytes other than zeros stand between its parts (`spans`, [(start, end)]) or after the last one."""
    for begin, end in sorted(spans) + [(len(data), len(data))]:
        if begin > start and data[start:begin].strip(b"\0"):
            raise Unreadable("bytes of an archive belong to none of its parts")
        start = max(start, end)


def _le(data, pos, size):
    return int.from_bytes(data[pos:pos + size], "little")


def _zip_unpack(info, packed, budget):
    """-> what the packed bytes of one zip member hold. Not zipfile's own reading: that stops at the size which the directory claims."""
    if info.compress_type == zipfile.ZIP_STORED:
        budget.take(len(packed))
        return packed
    if info.compress_type == zipfile.ZIP_DEFLATED:
        return _only(lambda: zlib.decompressobj(-15), packed, budget)
    if info.compress_type == zipfile.ZIP_BZIP2:
        return _only(bz2.BZ2Decompressor, packed, budget)
    if info.compress_type == zipfile.ZIP_LZMA and packed[2:4] == b"\x05\x00":        # as an .lzma file: the size is its own, or has an end mark
        size = b"\xff" * 8 if info.flag_bits & 2 else info.file_size.to_bytes(8, "little")
        return _only(lambda: lzma.LZMADecompressor(lzma.FORMAT_ALONE), packed[4:9] + size + packed[9:], budget)
    raise Unreadable("a zip member is packed in a way this check cannot read")


def _zip_descriptor(data, pos, info):
    """-> the end of the sizes that may stand behind a member's bytes (they must be the directory's own), or `pos` without them."""
    for mark in (b"PK\x07\x08", b""):
        for width in (8, 4):
            want = mark + info.CRC.to_bytes(4, "little") + info.compress_size.to_bytes(8, "little")[:width] + info.file_size.to_bytes(8, "little")[:width]
            if data[pos:pos + len(want)] == want:
                return pos + len(want)
    return pos


def _zip_member(data, info, budget):
    """-> (what one zip member holds, the index after it). Its own header must agree with the zip's directory."""
    at = info.header_offset
    flags, names, extra = _le(data, at + 6, 2), _le(data, at + 26, 2), _le(data, at + 28, 2)
    if (flags | info.flag_bits) & 0x1:
        raise Unreadable("a zip member is encrypted")
    name = data[at + 30:at + 30 + names]
    if data[at:at + 4] != b"PK\x03\x04" or _le(data, at + 8, 2) != info.compress_type or name != _zip_name(info):
        raise Unreadable("a zip member and the zip's directory do not agree")
    begin = at + 30 + names + extra
    end = begin + info.compress_size
    if end > len(data):
        raise Unreadable("a zip member lies outside the file")
    body = _zip_unpack(info, data[begin:end], budget)
    if len(body) != info.file_size or zlib.crc32(body) != info.CRC:
        raise Unreadable("a zip member does not have the size or the checksum that the zip's directory says")
    return body, _zip_descriptor(data, end, info) if flags & 0x8 else end


def _zip_name(info):
    return info.orig_filename.encode("utf-8" if info.flag_bits & 0x800 else "cp437")


def _zip_directory(data, z):
    """-> (start, end) of the zip's directory with its end record. The end record must be the end of the file."""
    pos, last = z.start_dir, len(data) - 22 - len(z.comment)
    for _info in z.infolist():
        pos += 46 + _le(data, pos + 28, 2) + _le(data, pos + 30, 2) + _le(data, pos + 32, 2)
    if pos < last and data[pos:pos + 4] == b"PK\x06\x06" and _le(data, pos + 4, 8) == 44:
        pos += 56 + 20                                                                        # the two records of a large zip
    if pos != last or data[last:last + 4] != b"PK\x05\x06" or _le(data, last + 20, 2) != len(z.comment):
        raise Unreadable("a zip has bytes after its end, or between its directory and its end")
    return z.start_dir, len(data)


def _zip_members(data, budget):
    out = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        notes, spans = [z.comment], [_zip_directory(data, z)]
        for info in z.infolist():
            notes += [info.orig_filename.encode("utf-8"), info.comment]
            body, end = _zip_member(data, info, budget)
            spans.append((info.header_offset, end))
            out.append((f"zip member {len(out) + 1}", body))
    first = min(begin for begin, _end in spans)
    _no_gaps(data, first, spans)
    before = [("what stands before the zip", data[:first])] if first else []
    names = "\n".join(x.decode(codec, errors="replace") for x in notes for codec in ("utf-8", "cp437"))
    return [("names and comments of the zip", names.encode("utf-8"))] + before + out


TAR_FILES, TAR_NOTES, TAR_EMPTY = (b"0", b"\0", b"7"), (b"L", b"K", b"x", b"g"), (b"1", b"2", b"3", b"4", b"5", b"6", b"V")
TAR_SPARSE = re.compile(rb"(?:^|\n)\d+ (?:size|GNU\.sparse\.[a-z]+)=")


def _tar_member(data, pos, budget):
    """The member whose header stands at `pos` -> (its header, its bytes, the index after it)."""
    info = tarfile.TarInfo.frombuf(data[pos:pos + 512], "utf-8", "surrogateescape")
    if info.type not in TAR_FILES + TAR_NOTES + TAR_EMPTY or info.size < 0 or (info.type in TAR_EMPTY and info.size):
        raise Unreadable("a tar holds a member of a kind this check cannot read")
    end = pos + 512 + info.size
    body, after = data[pos + 512:end], end + -info.size % 512
    if len(body) != info.size or after > len(data) or data[end:after].strip(b"\0"):
        raise Unreadable("a tar member is cut short, or has bytes after its end")
    if info.type in (b"x", b"g") and TAR_SPARSE.search(body):
        raise Unreadable("a tar holds a member of a kind this check cannot read")
    budget.take(info.size)
    return info, body, after


def _tar_members(data, budget):
    """Walked here and not by tarfile, which takes a damaged header or a second archive for the end without a word."""
    out, names, pos = [], [], 0
    while data[pos:pos + 512].strip(b"\0"):
        info, body, pos = _tar_member(data, pos, budget)
        names += [info.name, info.linkname, info.uname, info.gname]
        out.append((f"tar member {len(out) + 1}", body.rstrip(b"\0") if info.type in TAR_NOTES else body))
    if len(data) - pos < 1024 or data[pos:].strip(b"\0"):
        raise Unreadable("a tar does not end at its end mark")
    return [("names of the tar", "\n".join(names).encode("utf-8", errors="surrogateescape"))] + out


def _woff_block(data, span, size, budget):
    """-> the bytes of one block of a WOFF file, unpacked when its own size is not `size`, the size it has unpacked."""
    body = data[span[0]:span[1]]
    if len(body) != span[1] - span[0]:
        raise Unreadable("a WOFF block lies outside the file")
    out = _only(zlib.decompressobj, body, budget) if len(body) != size else body
    if len(out) != size:
        raise Unreadable("a WOFF block does not have the size that its directory says")
    return out


def _woff_members(data, budget):
    """The tables (each behind the mark of a font, which is what it is a part of), the packed metadata and the private block."""
    def number(at, size=4):
        return int.from_bytes(data[at:at + size], "big")
    count, out = number(12, 2), []
    spans = [(0, 44 + 20 * count)]
    for k in range(count):
        offset, packed, size = (number(48 + 20 * k + i) for i in (0, 4, 8))
        spans.append((offset, offset + packed))
        out.append((f"WOFF table {k + 1}", b"\x00\x01\x00\x00" + _woff_block(data, spans[-1], size, budget)))
    for label, at, packed, size in (("WOFF metadata", number(24), number(28), number(32)), ("WOFF private block", number(36), number(40), number(40))):
        if packed or size:
            spans.append((at, at + packed))
            out.append((label, _woff_block(data, spans[-1], size, budget)))
    if number(8) != len(data):
        raise Unreadable("a WOFF file does not have the size that its header says")
    _no_gaps(data, 0, spans)
    return out


# the chunks of a PNG that hold no packed text: the pixels, numbers about them, and text that stands there as it is
PNG_PLAIN = frozenset((b"IHDR PLTE IDAT IEND tRNS cHRM gAMA sBIT sRGB cICP mDCV cLLI bKGD hIST pHYs sPLT eXIf tIME acTL fcTL fdAT "
                       b"oFFs pCAL sCAL sTER gIFg gIFx tEXt iDOT vpAg caNv orNT").split())


def _png_chunk(kind, body, budget):
    """-> [(label, bytes)]: what one chunk holds packed. A chunk of a kind that is not known is read as runs of characters."""
    key, _zero, rest = body.partition(b"\0")
    if kind in PNG_PLAIN or (kind == b"iTXt" and rest[:1] == b"\0"):
        return _inside(b"\0" + body, budget) + ([] if kind in (b"IDAT", b"fdAT") else _zlib_inside(body, budget))
    if kind in (b"zTXt", b"iCCP"):
        method, packed = rest[:1], rest[1:]
    elif kind == b"iTXt" and rest[:1] == b"\x01":
        method, packed = rest[1:2], rest[2:].partition(b"\0")[2].partition(b"\0")[2]
    else:
        return [("a PNG chunk of an unknown kind", Runs(body))]
    if method != b"\0":
        raise Unreadable("a PNG's text is packed in a way this check cannot read")
    text = _only(zlib.decompressobj, packed, budget)
    return [("PNG colour profile", text)] if kind == b"iCCP" else [("PNG text chunk", key + b"\n" + text)]


def _png_walk(data, pos, budget):
    """The PNG that begins at `pos` -> (what its chunks hold packed, the index after it). Every chunk's checksum must be right."""
    out, pos, kind = [], pos + len(PNG), b""
    while kind != b"IEND":
        size, kind = int.from_bytes(data[pos:pos + 4], "big"), data[pos + 4:pos + 8]
        body, check = data[pos + 8:pos + 8 + size], data[pos + 8 + size:pos + 12 + size]
        if len(check) != 4 or zlib.crc32(kind + body) != int.from_bytes(check, "big"):
            raise Unreadable("a PNG is damaged or cut short: its chunks do not lead to its end")
        out += [(f"{label} {len(out) + k}", text) for k, (label, text) in enumerate(_png_chunk(kind, body, budget), 1)]
        pos += 12 + size
    return out, pos


def _png_members(data, budget):
    out, end = _png_walk(data, 0, budget)
    if end != len(data):
        raise Unreadable("a PNG has bytes after its end")
    return out


PIXELS = (b"IDAT", b"fdAT")


def without_pixels(data):
    """-> the bytes of a PNG without the bodies of its pixel chunks (IDAT, fdAT): what its text is read from. The length, kind and
    checksum of those chunks stay, and so does every other byte: the other chunks, a chunk that is cut short, bytes after IEND."""
    if not data.startswith(PNG):
        return data
    out, pos = [], len(PNG)
    while pos + 12 <= len(data):
        size, kind = int.from_bytes(data[pos:pos + 4], "big"), data[pos + 4:pos + 8]
        end = pos + 12 + size
        if kind in PIXELS and end <= len(data):
            out.append((pos + 8, end - 4))
        if kind == b"IEND":
            break
        pos = end
    kept, start = [], 0
    for begin, end in out:
        kept.append(data[start:begin])
        start = end
    return b"".join(kept) + data[start:]


def _whole_stream(data, budget):
    """-> [(label, bytes)] when ALL of the bytes are one zlib or deflate stream (neither has a mark that tells it from a text)."""
    for label, bits in (("zlib content", 15), ("deflate content", -15)):
        probe = Budget(budget.left)
        try:
            out, rest = _drain(lambda bits=bits: zlib.decompressobj(bits), data, probe)
        except OverLimit:
            raise
        except (Unreadable, zlib.error):
            continue
        rest = rest.strip(b"\0\t\n\r ")
        if rest and bits > 0:
            raise Unreadable("there are more bytes after the end of packed content")    # zlib has a checksum, so this is no chance
        if out and not rest:
            budget.take(len(out))
            return [(label, out)]
    return []


# packed content that begins somewhere inside other content: the marks that are long enough not to stand there by chance
GZIP_INSIDE = rb"\x1f\x8b\x08[\x00-\x1f]....[\x00\x02\x04][\x00-\x0d\xff]"
INSIDE = re.compile(b"(?P<gzip>" + GZIP_INSIDE + rb")|(?P<bzip2>BZh[1-9]1AY&SY)|(?P<xz>\xfd7zXZ\x00)|(?P<png>\x89PNG\r\n\x1a\n)|"
                    rb"(?P<zip>PK\x03\x04)|(?P<other>7z\xbc\xaf\x27\x1c|Rar!\x1a\x07|\x28\xb5\x2f\xfd|\x04\x22\x4d\x18|%PDF-[12]\.|MSCF\0\0\0\0|wOFF\0\x01\0\0|wOFFOTTO|wOF2)",
                    re.DOTALL)


def _inside(data, budget, pictures=None):
    """-> [(label, bytes)]: the packed streams and the PNG pictures that begin inside content that is not packed itself (an icon's
    pictures, a font's packed drawings, an archive behind a picture). One that cannot be unpacked is a refusal. The (start, end)
    of each PNG that was walked is added to `pictures`."""
    out, pos = [], 1
    while True:
        m = INSIDE.search(data, pos)
        if not m:
            return out
        name = m.lastgroup
        if name in ("zip", "other"):
            raise Unreadable("packed content that this check cannot read begins inside it")
        if name == "png":
            found, pos = _png_walk(data, m.start(), budget)
            if pictures is not None:
                pictures.append((m.start(), pos))
        else:
            body, rest = _drain(STREAMS[name][0], data[m.start():], budget)
            found, pos = [(f"{name} content", body)], len(data) - len(rest)
        out += [(f"{label}, inside at byte {m.start()}", body) for label, body in found]


ZLIB_MARK = re.compile(rb"\x78[\x01\x5e\x9c\xda]")


def _zlib_inside(data, budget, walked=()):
    """-> [(label, Runs)]: the zlib streams that begin inside other content, but not inside the (start, end) spans of `walked` (PNG
    pictures read already). Their mark is two bytes long and stands in any picture by chance, so one that does not unpack is none;
    one that does has the right checksum, which is no chance. What it holds is read as runs of characters, never as a file."""
    out, pos = [], 0
    while True:
        m = ZLIB_MARK.search(data, pos)
        if not m:
            return out
        skip = next((end for start, end in walked if start <= m.start() < end), None)
        if skip is not None:
            pos = skip
            continue
        probe, pos = Budget(budget.left), m.start() + 1
        try:
            body, rest = _drain(zlib.decompressobj, memoryview(data)[m.start():], probe)
        except OverLimit:
            raise
        except (Unreadable, zlib.error):
            continue
        if body:
            budget.take(len(body))
            out.append((f"zlib content, inside at byte {m.start()}", Runs(body)))
            pos = len(data) - len(rest)


def _binary_members(data, budget):
    pictures = []
    found = _inside(data, budget, pictures)
    return found + _zlib_inside(data, budget, pictures)


def _runs_members(data, budget):
    """Runs: a stream that is all of them, and the packed content that begins inside them, from their first byte on."""
    return _whole_stream(data, budget) or _inside(b"\0" + data, budget) + _zlib_inside(data, budget)


def _text_members(data, budget):
    whole = _whole_stream(data, budget)
    return whole if whole or decode_strict(data, "utf-8") is not None else _binary_members(data, budget)


STREAMS = {"gzip": (lambda: zlib.decompressobj(31), lambda d: d[:3] == b"\x1f\x8b\x08"), "bzip2": (bz2.BZ2Decompressor, is_bzip2),
           "xz": (lambda: lzma.LZMADecompressor(lzma.FORMAT_XZ), lambda d: d[:6] == b"\xfd7zXZ\x00")}


def _one_stream(name):
    step, starts = STREAMS[name]
    return lambda data, budget: _streams(f"{name} content", step, starts, data, budget)


UNPACKERS = {"zip": _zip_members, "tar": _tar_members, "woff": _woff_members, "png": _png_members, "text": _text_members, RUNS: _runs_members,
             "zlib": lambda data, budget: [("zlib content", _only(zlib.decompressobj, data.rstrip(b"\0\r\n"), budget))],
             **{name: _one_stream(name) for name in STREAMS}, **{name: _binary_members for name, _test in KNOWN_BINARY}}
UNPACK_ERRORS = (zipfile.BadZipFile, tarfile.TarError, zlib.error, lzma.LZMAError, OSError, EOFError, ValueError, RuntimeError,
                 NotImplementedError, KeyError, IndexError, MemoryError)


def members(data, kind, budget):
    """-> [(label, bytes)]: what content of `kind` holds packed, one level deep. Raises Unreadable when it cannot be unpacked."""
    try:
        return UNPACKERS[kind](data, budget)
    except Unreadable:
        raise
    except UNPACK_ERRORS as e:
        raise Unreadable(f"its {kind} content cannot be unpacked ({type(e).__name__})") from None


# ---- the signature of a commit ------------------------------------------------------------------------------------------------

ARMOR = re.compile(r"-----BEGIN ([A-Z0-9 ]+)-----")
ARMOR_CHECK = re.compile(r"=[A-Za-z0-9+/]{4}")
BASE64_LINE = re.compile(r"[A-Za-z0-9+/]+={0,2}")
CMS_SIGNED = b"\x06\x09\x2a\x86\x48\x86\xf7\x0d\x01\x07\x02"


def _crc24(data):
    """The checksum of an OpenPGP armor."""
    crc = 0xB704CE
    for byte in data:
        crc ^= byte << 16
        for _ in range(8):
            crc = (crc << 1) ^ (0x1864CFB if crc & 0x800000 else 0)
    return crc


def _pgp_packet(raw, pos):
    """The OpenPGP packet at `pos` -> (its tag, the start of its body, the end of it). Raises IndexError when there is none."""
    first, one = raw[pos], raw[pos + 1]
    if first >= 0xC0:
        start, size = pos + 2, one
        if 192 <= one < 224:
            start, size = pos + 3, ((one - 192) << 8) + raw[pos + 2] + 192
        elif one == 255:
            start, size = pos + 6, int.from_bytes(raw[pos + 2:pos + 6], "big")
        elif one >= 224:
            raise IndexError("a packet in parts")
        return first & 0x3F, start, start + size
    width = (1, 2, 4, 0)[first & 3]
    if first < 0x80 or not width:
        raise IndexError("no packet, or one without a length")
    start = pos + 1 + width
    return first >> 2 & 0xF, start, start + int.from_bytes(raw[pos + 1:start], "big")


def is_pgp_signature(raw):
    """True when the bytes are OpenPGP signature packets from the first byte to the last one."""
    pos = 0
    try:
        while pos < len(raw):
            tag, start, pos = _pgp_packet(raw, pos)
            if tag != 2 or raw[start] not in (3, 4, 5, 6):
                return False
    except IndexError:
        return False
    return pos == len(raw) > 0


def is_ssh_signature(raw):
    """True when the bytes are one SSH signature: its mark, version 1 and five fields that end where the bytes do."""
    pos = 10
    for _field in range(5):
        pos += 4 + int.from_bytes(raw[pos:pos + 4], "big")
    return raw[:10] == b"SSHSIG\0\0\0\x01" and pos == len(raw)


def is_cms_signature(raw):
    """True when the bytes are one signed message of X.509: a sequence that ends where the bytes do and begins with its type."""
    if raw[:2] == b"\x30\x80":
        return raw[2:13] == CMS_SIGNED and raw.endswith(b"\0\0")
    size = raw[1] & 0x7F if len(raw) > 1 and raw[1] & 0x80 else 0
    return (raw[:1] == b"\x30" and 0 < size <= 4 and raw[2 + size:13 + size] == CMS_SIGNED
            and 2 + size + int.from_bytes(raw[2:2 + size], "big") == len(raw))


SIGNATURES = {"PGP SIGNATURE": is_pgp_signature, "PGP MESSAGE": is_pgp_signature, "SSH SIGNATURE": is_ssh_signature,
              "SIGNED MESSAGE": is_cms_signature, "PKCS7": is_cms_signature, "CMS": is_cms_signature}


def _decoded(lines):
    """-> the bytes that the base64 lines among `lines` hold, all together, as far as they decode."""
    text = "".join(x.strip().rstrip("=") for x in lines if BASE64_LINE.fullmatch(x.strip()))
    text = text[:len(text) - (len(text) % 4 == 1)]
    try:
        return base64.b64decode(text + "=" * (-len(text) % 4), validate=True)
    except (binascii.Error, ValueError):
        return b""


def _proven(label, body):
    """True when `body`, the lines of an armor after its own headers, is a signature and nothing else: full lines of one length (60
    letters or more) and a shorter last one, the right OpenPGP checksum when there is one, and bytes that are a whole signature."""
    check = body[-1] if label.startswith("PGP") and body and ARMOR_CHECK.fullmatch(body[-1]) else None
    lines = body[:-1] if check else body
    if not lines or not all(BASE64_LINE.fullmatch(x) for x in lines) or any("=" in x for x in lines[:-1]):
        return False
    widths = {len(x) for x in lines[:-1]} or {max(60, len(lines[-1]))}
    if len(widths) != 1 or min(widths) < 60 or len(lines[-1]) > min(widths):
        return False
    raw = _decoded(lines)
    if check and base64.b64decode(check[1:]) != _crc24(raw).to_bytes(3, "big"):
        return False
    return SIGNATURES[label](raw)


# What a proven signature holds that is random, and that is left out of the reading: only what its structure proves, at the exact
# length of its kind. Whatever does not parse exactly is read as text (see `signature_lines`). The shape and the length of a field
# are checked; that its bytes are random cannot be: a term that is as short as such a field, laid in one, is not found.
OPENPGP_HASH_SIZE = {1: 16, 2: 20, 3: 20, 8: 32, 9: 48, 10: 64, 11: 28, 12: 32, 14: 64}      # the digest sizes of the hash algorithms
OPENPGP_SALT_SIZE = {8: 16, 9: 24, 10: 32, 11: 16, 12: 16, 14: 32}                          # the salt of a version 6 signature, by hash
SUBPACKET_SIZE = {2: 4, 3: 4, 9: 4, 4: 1, 7: 1, 23: 1, 25: 1, 27: 1, 30: 1, 5: 2, 16: 8}      # times, flags and the issuer's key id
# lists of algorithm numbers: a byte of the list must be a number that is assigned (the private ones, 100 to 110, are letters)
SUBPACKET_LIST = {11: frozenset(range(0, 14)), 21: frozenset(range(0, 16)), 22: frozenset(range(0, 4)), 34: frozenset(range(0, 4))}
MPI_COUNT = {1: 1, 2: 1, 3: 1, 17: 2, 19: 2, 22: 2}                                          # RSA, DSA, ECDSA, EdDSA (legacy): MPIs
MPI_MAX_BYTES = {22: 32}                                                                     # EdDSA (legacy) is Ed25519: each MPI at most 32 bytes
FIXED_VALUE = {27: 64, 28: 114}                                                              # Ed25519 and Ed448: bytes of the value


def _fingerprint_ok(content):
    return (len(content) == 21 and content[0] == 4) or (len(content) == 33 and content[0] in (5, 6))


def _random_subpacket(kind, content, hash_algo):
    """True when a subpacket's content is of the exact length (and shape) of a kind whose bytes are random, a time or a flag."""
    if kind in SUBPACKET_SIZE:
        return len(content) == SUBPACKET_SIZE[kind]
    if kind in SUBPACKET_LIST:
        return 0 < len(content) <= 16 and all(b in SUBPACKET_LIST[kind] for b in content)
    if kind == 39:                                                  # pairs of (cipher, AEAD mode)
        return 0 < len(content) <= 32 and len(content) % 2 == 0 and all(c < 14 and a < 4 for c, a in zip(content[::2], content[1::2]))
    if kind in (33, 35):
        return _fingerprint_ok(content)
    if kind == 12:                                                  # class (high bit set), algorithm, fingerprint
        return len(content) in (22, 34) and bool(content[0] & 0x80)
    if kind == 31:                                                  # public key algorithm, hash algorithm, digest
        return len(content) > 2 and OPENPGP_HASH_SIZE.get(content[1]) == len(content) - 2
    return False                                                    # a kind not listed (37, attested certifications, too) is read


def _mpis(data, count, most=None):
    """True when `data` is exactly `count` MPIs: a bit count, then the bytes that it needs (at most `most`), and nothing after."""
    pos = 0
    for _ in range(count):
        if pos + 2 > len(data):
            return False
        bits = int.from_bytes(data[pos:pos + 2], "big")
        size = (bits + 7) // 8
        if bits == 0 or pos + 2 + size > len(data) or (most is not None and size > most):
            return False
        pos += 2 + size
    return pos == len(data)


def _subpackets(area):
    """-> [(kind, content)] of the subpackets in `area`. Raises ValueError unless they fill it exactly."""
    found, pos = [], 0
    while pos < len(area):
        first = area[pos]
        if first < 192:
            start, size = pos + 1, first
        elif first < 255:
            start, size = pos + 2, (((first - 192) << 8) + area[pos + 1] + 192 if pos + 1 < len(area) else -1)
        else:
            start, size = pos + 5, int.from_bytes(area[pos + 1:pos + 5], "big")
        if size < 1 or start + size > len(area):
            raise ValueError("a subpacket that does not fit its area")
        found.append((area[start] & 0x7F, area[start + 1:start + size]))
        pos = start + size
    return found


def _value_is_random(body, pos, version):
    """True when `body[pos + 2:]` (after the two bytes of the hash prefix) is, exactly, the signature value of the algorithm that the
    body names; for a version 6 packet, a salt of the size of its hash comes first (a version 5 packet is tried both ways)."""
    algo, hash_algo, rest = body[2], body[3], body[pos + 2:]
    layouts = [rest] if version in (4, 5) else []
    if version in (5, 6) and rest and rest[0] == OPENPGP_SALT_SIZE.get(hash_algo) and len(rest) >= 1 + rest[0]:
        layouts.append(rest[1 + rest[0]:])
    return any((algo in FIXED_VALUE and len(value) == FIXED_VALUE[algo]) or (algo in MPI_COUNT and _mpis(value, MPI_COUNT[algo], MPI_MAX_BYTES.get(algo)))
               for value in layouts)


def _signature_text(body):
    """-> the fields of one OpenPGP signature that are read as text. Left out are only the bytes that its structure proves random, at
    their exact length: the times, flags, key id and fingerprints of subpackets of those kinds, the hash prefix, a version 6 salt and
    the signature value. A notation, user id, policy URI, key server, regular expression, reason, key block, a signature inside a
    signature and a kind not known are read, and so is every subpacket that is not of the length of its kind and whatever stands after
    or in place of the signature value. A version 3 packet is read whole (ValueError) unless it parses exactly. Raises ValueError for a
    body that is no signature, or has a part that does not fit."""
    version = body[0] if body else 0
    if version == 3:
        return _version3_text(body)
    if version not in (4, 5, 6):
        raise ValueError("no known version")
    if len(body) < 4:
        raise ValueError("no signature")
    width, pos, fields = (2 if version == 4 else 4), 4, []
    for _area in ("hashed", "unhashed"):
        found, pos = _area_text(body, pos, width)
        fields += found
    if len(body) < pos + 2:
        raise ValueError("no signature value")
    if not _value_is_random(body, pos, version):
        fields.append(body[pos:])                      # no exact value of a known algorithm: all that stands there is read
    return fields


def _version3_text(body):
    """-> [] for a version 3 signature packet that parses exactly, as no part of it is read as text. Raises ValueError for any other."""
    # version, 5, type, time (4), key id (8), algorithm, hash algorithm, hash prefix (2), then the MPIs of the value: nothing else
    if len(body) < 19 or body[1] != 5 or body[15] not in MPI_COUNT or not _mpis(body[19:], MPI_COUNT[body[15]], MPI_MAX_BYTES.get(body[15])):
        raise ValueError("a version 3 packet that does not parse")
    return []


def _area_text(body, pos, width):
    """-> (fields, position after the area): the text fields of the subpacket area of `body` that starts at `pos` with a size of
    `width` bytes. Raises ValueError for an area or a notation that does not fit."""
    size = int.from_bytes(body[pos:pos + width], "big")
    if len(body[pos:pos + width]) < width or pos + width + size > len(body):
        raise ValueError("a subpacket area that does not fit")
    fields = []
    for kind, content in _subpackets(body[pos + width:pos + width + size]):
        fields += _subpacket_text(kind, content, body[3])
    return fields, pos + width + size


def _subpacket_text(kind, content, hash_algo):
    """-> the fields of one subpacket that are read as text: a notation's name and value, a signature inside it, a kind 29 subpacket after
    its first byte, and the whole of any other that is not proven random. Raises ValueError for a notation that does not fit."""
    if kind == 20:
        name_size, value_size = int.from_bytes(content[4:6], "big"), int.from_bytes(content[6:8], "big")
        if len(content) != 8 + name_size + value_size:
            raise ValueError("a notation that does not fit")
        return [content[8:8 + name_size], content[8 + name_size:]]
    if kind == 32:
        return _signature_text(content)
    if kind == 29:
        return [content[1:]]
    return [] if _random_subpacket(kind, content, hash_algo) else [content]


def _pgp_text(raw):
    """-> the text fields of the OpenPGP signatures that are `raw`, from the first byte to the last one. Raises ValueError or IndexError."""
    fields, pos = [], 0
    while pos < len(raw):
        _tag, start, pos = _pgp_packet(raw, pos)
        fields += _signature_text(raw[start:pos])
    return fields


def _strings(data, count=None):
    """-> the SSH strings (four bytes of size, then the bytes) that `data` is, exactly; None when it is not that."""
    found, pos = [], 0
    while pos < len(data):
        if pos + 4 > len(data):
            return None
        size = int.from_bytes(data[pos:pos + 4], "big")
        if pos + 4 + size > len(data):
            return None
        found.append(data[pos + 4:pos + 4 + size])
        pos += 4 + size
    return found if count is None or len(found) == count else None


OPENSSH = b"@".join((b"", b"openssh.com"))               # the ending of the names of the key types of a security key (written in parts: it is no address)
CURVE_POINT = {b"nistp256": 65, b"nistp384": 97, b"nistp521": 133}
CURVE_SCALAR = {b"nistp256": 33, b"nistp384": 49, b"nistp521": 67}      # the most bytes of r or s of a signature (a leading zero byte included)


def _ssh_key_text(blob):
    """-> the fields of an SSH public key that are text, when it is a plain public key of a known type that parses exactly (its numbers
    are left out); None for a certificate, an unknown type or bytes that do not parse: those are read whole."""
    parts = _strings(blob)
    if not parts:
        return None
    kind, rest = parts[0], parts[1:]
    if kind == b"ssh-ed25519" and len(rest) == 1 and len(rest[0]) == 32:
        return [kind]
    if kind == b"ssh-rsa" and len(rest) == 2:
        return [kind]
    if kind == b"ssh-dss" and len(rest) == 4:
        return [kind]
    if kind.startswith(b"ecdsa-sha2-") and len(rest) == 2 and rest[0] == kind[11:] and len(rest[1]) == CURVE_POINT.get(rest[0], -1):
        return [kind, rest[0]]
    if kind == b"sk-ssh-ed25519" + OPENSSH and len(rest) == 2 and len(rest[0]) == 32:
        return [kind, rest[1]]
    if kind == b"sk-ecdsa-sha2-nistp256" + OPENSSH and len(rest) == 3 and rest[0] == b"nistp256" and len(rest[1]) == 65:
        return [kind, rest[0], rest[2]]
    return None


def _ssh_signature_text(blob):
    """-> the fields of an SSH signature blob that are text (the name of its algorithm) when its value parses exactly; None else."""
    parts = _strings(blob, 2)
    if not parts:
        return None
    name, value = parts
    if name == b"ssh-ed25519" and len(value) == 64:
        return [name]
    if name in (b"rsa-sha2-256", b"rsa-sha2-512", b"ssh-rsa") and value:
        return [name]
    if name.startswith(b"ecdsa-sha2-") and name[11:] in CURVE_SCALAR:
        numbers = _strings(value, 2)
        if numbers and all(len(x) <= CURVE_SCALAR[name[11:]] for x in numbers):
            return [name]
    return None


def _ssh_text(raw):
    """-> the fields of an SSH signature that are text: the namespace, the reserved field and the name of the hash; the key too and the
    signature blob unless they parse exactly (a plain public key of a known type, a signature of a known algorithm), and then only
    their names. A certificate is read whole. Not the numbers of the key and not the value."""
    fields, pos = [], 10
    for number in range(5):
        size = int.from_bytes(raw[pos:pos + 4], "big")
        field = raw[pos + 4:pos + 4 + size]
        if number in (1, 2, 3):
            fields.append(field)
        elif number in (0, 4):
            kept = (_ssh_key_text if number == 0 else _ssh_signature_text)(field)
            fields += [field] if kept is None else kept
        pos += 4 + size
    return [f for f in fields if f]


SIGNATURE_TEXT = {"PGP SIGNATURE": _pgp_text, "PGP MESSAGE": _pgp_text, "SSH SIGNATURE": _ssh_text}     # X.509 (CMS): all of it is read


def signature_lines(lines):
    """-> the lines that stand for a signature header's value. Every line as it stands, and the bytes that its base64 holds. Only the
    base64 lines and the checksum of a PROVEN signature are left out as they stand: random letters match a short rule by chance,
    and nobody wrote them. Of a proven OpenPGP or SSH signature the bytes are read as text except those that the structure proves
    random at their exact length (see `_signature_text` and `_ssh_text`): the signature value, the hash prefix, a salt, and a time, a
    flag, a key id or a fingerprint of the length of its kind. Whatever does not parse exactly, or is not of that length, is read.
    The fields that are read are matched one by one, and joined (also with a zero byte after them, which makes them read as wide
    characters too), so that a term split over two fields is found. A signature whose fields do not parse is read whole, as before.
    Whatever is not proven is matched both ways."""
    m = ARMOR.fullmatch(lines[0]) if lines else None
    end = lines.index(f"-----END {m.group(1)}-----") if m and f"-----END {m.group(1)}-----" in lines else 0
    start = 1
    if m and m.group(1).startswith("PGP"):
        start = next((k + 1 for k in range(1, end) if not lines[k].strip()), end)
    proven = end and m.group(1) in SIGNATURES and _proven(m.group(1), lines[start:end])
    pieces = [_decoded(lines[start:end] if proven else lines)]
    if proven and m.group(1) in SIGNATURE_TEXT:
        try:
            pieces = SIGNATURE_TEXT[m.group(1)](pieces[0])
        except (ValueError, IndexError):
            pass                                  # fields that do not parse: the whole of the bytes is read as text, as before
    kept = lines[:start] + lines[end:] if proven else lines
    if proven and pieces and m.group(1) in SIGNATURE_TEXT:
        pieces = pieces + [b"".join(pieces), b"".join(pieces) + b"\0"]       # a term may stand over two fields; a wide one without a zero byte
    held = [t for piece in pieces for _label, text in texts(piece) for t in text.splitlines()]
    return kept + [""] + held


# ---- a commit or a tag object, whole ------------------------------------------------------------------------------------------

NAMED_HEADERS = ("tree", "parent", "author", "committer", "encoding", "mergetag", "gpgsig", "gpgsig-sha256", "object", "type", "tag", "tagger")
PEOPLE = ("author", "committer", "tagger")
SIGNED = ("gpgsig", "gpgsig-sha256")
IDENTITY = re.compile(rb"^(.*) <([^<>]*)> \d+ [+-]\d{4}$")
OBJECT_ID = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")


def split_object(raw):
    """-> ([[header name, value]], message), all bytes. A continuation line (it starts with a space) belongs to the header
    above it. Raises ValueError for bytes that are no commit or tag object: no end of the header."""
    head, sep, message = raw.partition(b"\n\n")
    if not sep:
        if not raw.endswith(b"\n"):
            raise ValueError("no end of header")
        head = raw[:-1]                      # an object with an empty message ends at its header
    headers = []
    for line in head.split(b"\n"):
        if line.startswith(b" ") and headers:
            headers[-1][1] += b"\n" + line[1:]
        else:
            name, _space, value = line.partition(b" ")
            headers.append([name, value])
    return headers, message


def commit_parents(headers):
    """-> the parent ids of a commit. Raises ValueError unless the header has exactly one tree, one author and one committer
    of the form `name <address> seconds zone`, and every parent is an object id."""
    values = {}
    for name, value in headers:
        values.setdefault(name, []).append(value)
    if any(len(values.get(k, [])) != 1 for k in (b"tree", b"author", b"committer")):
        raise ValueError("not exactly one tree, author and committer")
    if not all(IDENTITY.match(values[k][0]) for k in (b"author", b"committer")):
        raise ValueError("an identity line that is not `name <address> seconds zone`")
    parents = [v.decode("ascii", errors="replace") for v in values.get(b"parent", [])]
    if not all(OBJECT_ID.fullmatch(p) for p in parents):
        raise ValueError("a parent that is not an object id")
    return parents


def declared_codecs(headers):
    """-> (the Python codec names of the object's `encoding` headers, also of a tag inside it; whether one is not known)."""
    found, unknown = [], False
    for name, value in headers:
        if name == b"mergetag":
            more, bad = declared_codecs(_tag_headers(value))
            found, unknown = found + more, unknown or bad
        if name == b"encoding":
            try:
                codec = codecs.lookup(value.decode("ascii", errors="replace").strip()).name
                b"a b".decode(codec, errors="replace")                # a codec that is none for text (hex, zlib) raises here
                found.append(codec)
            except (LookupError, UnicodeError, ValueError):
                unknown = True
    return found, unknown


def _tag_headers(value):
    """-> the headers of the tag object that a mergetag header holds, [] when it holds none."""
    try:
        return split_object(value + b"\n")[0]
    except ValueError:
        return []


def _person_lines(place, value, text):
    """The lines of an author, committer or tagger header: the name, the address, and the two as one line (a term may be
    split over them). A value that is not `name <address> seconds zone` is read as it stands."""
    m = IDENTITY.match(value)
    if not m:
        return [(place, t) for t in text(value).splitlines()]
    name, address = text(m.group(1)), text(m.group(2))
    parts = ((f"{place} name", name), (f"{place} address", address), (f"{place} name and address", f"{name} {address}"))
    return [(where, t) for where, part in parts for t in part.splitlines()]


def _header_lines(header, text, allowed):
    name, value = header
    place, lines = name.decode("ascii", errors="replace"), text(value).splitlines()
    if place not in NAMED_HEADERS:
        return [("the name of a header", t) for t in text(name).splitlines()] + [("a header", t) for t in lines]
    if place in PEOPLE:
        m = IDENTITY.match(value)
        if place == "committer" and m and (m.group(1), m.group(2)) in allowed:
            return []
        return _person_lines(place, value, text)
    if place in SIGNED:
        lines = signature_lines(lines)
    out = [(place, t) for t in lines]
    for inner, who in _tag_headers(value) if place == "mergetag" else ():
        if inner == b"tagger":
            out += _person_lines("mergetag tagger", who, text)
    return out


def object_lines(raw, codec, allowed=()):
    """-> [(place, text)]: every line of a commit or tag object decoded with `codec`: each header under its name (a header
    that this module does not know under "a header", its name as a line of its own), then the message line by line, as it stands.
    A committer whose (name, address) is in `allowed` is left out; the caller decides when that applies."""
    def text(data):
        return data.decode(codec, errors="replace")
    headers, message = split_object(raw)
    out = []
    for header in headers:
        out += _header_lines(header, text, allowed)
    return out + [(f"message line {n}", t) for n, t in enumerate(text(message).splitlines(), 1)]


def object_readings(raw, allowed=()):
    """-> ([(label, [(place, text)])], problem): the object read as UTF-8, also as latin-1 when it is not UTF-8 as a whole (one byte
    that is not UTF-8 must not hide the rest), also by each `encoding` header, and, when it holds a zero byte, its runs of UTF-16 and
    UTF-32. `problem` names an encoding that Python does not know."""
    headers, _message = split_object(raw)
    found, unknown = declared_codecs(headers)
    plain = ["utf-8"] if decode_strict(raw, "utf-8") is not None else ["utf-8", "iso8859-1"]
    labels = {"utf-8": "", "iso8859-1": "as latin-1"}
    out = [(labels.get(codec, f"as {codec}"), object_lines(raw, codec, allowed)) for codec in dict.fromkeys(plain + found)]
    if b"\0" in raw:
        out += [(label, [("text of the object", t) for t in text.splitlines()]) for label, text in wide_runs(raw)]
    return out, "its `encoding` header names an encoding that Python does not know" if unknown else None


# ---- the repository -----------------------------------------------------------------------------------------------------------

GIT_SECONDS = 120
BATCH_BYTES = 64 * 1024 * 1024
PARTIAL = r"^(remote\..*\.(promisor|partialclonefilter)|extensions\.partialclone)$"
MODES = (b"100644", b"100755", b"120000", b"160000")        # file, executable file, link, submodule
LINK_MODE, SUBMODULE_MODE = b"120000", b"160000"


class Refused(Exception):
    """The scan cannot vouch for what it was asked to read. The text is one sentence and never holds a path of the change."""


RUNNING = set()                                             # every git that has not answered yet (end_running ends them)


class Git:
    """git for one repository, read only, with a time limit, and deaf to the caller's and the machine's settings."""

    def __init__(self, repo, seconds=GIT_SECONDS):
        self.repo, self.seconds, self.trees, self.empty_folders, self.nothing = str(repo), seconds, {}, {}, None
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1",
                        GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", LC_ALL="C")

    def answer(self, *args, data=None):
        """-> (exit code, stdout bytes). Raises Refused when git cannot be started or does not answer in time."""
        cmd = ["git", "--no-replace-objects", "-C", self.repo, *args]
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, env=self.env, start_new_session=True)
        except OSError:
            raise Refused("git could not be started") from None
        RUNNING.add(p)
        try:
            out, _err = p.communicate(data, timeout=self.seconds)
        except subprocess.TimeoutExpired:
            _kill_group(p)
            raise Refused(f"git {args[0]} did not answer within {self.seconds} s") from None
        finally:
            RUNNING.discard(p)
        return p.returncode, out

    def read(self, *args, data=None):
        rc, out = self.answer(*args, data=data)
        if rc != 0:
            raise Refused(f"git {args[0]} failed (exit {rc}): a commit, a tree or an object of the range cannot be read")
        return out


def _kill_group(p):
    """End a git that ran out of time, with everything it started (a helper left alive would hold the pipe open)."""
    try:
        os.killpg(p.pid, 9)
    except OSError:
        p.kill()
    try:
        p.communicate(timeout=5)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        pass


def end_running():
    """End every git that is still running: for a scan that has to stop at once."""
    for p in list(RUNNING):
        try:
            os.killpg(p.pid, 9)
        except OSError:
            pass


def preflight(git):
    """Refuse a repository in which git's answers are not the history itself: shallow, partial, or with a grafts file."""
    if git.read("rev-parse", "--is-shallow-repository").strip() != b"false":
        raise Refused("the repository is shallow, so the history of the range is not all here (fetch-depth 0 needed)")
    common = pathlib.Path(git.repo, git.read("rev-parse", "--git-common-dir").decode("utf-8", errors="surrogateescape").strip())
    if (common / "info" / "grafts").exists():
        raise Refused("the repository has a grafts file, which gives commits other parents than their own")
    rc, out = git.answer("config", "--get-regexp", PARTIAL)
    if rc not in (0, 1) or out.strip():
        raise Refused("the repository is a partial clone (or its settings cannot be read): its objects are not all here")


def resolve(git, ref):
    """-> the id of the commit that `ref` names, or None."""
    rc, out = git.answer("rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}")
    sha = out.decode("ascii", errors="replace").strip()
    return sha if rc == 0 and OBJECT_ID.fullmatch(sha) else None


def commits_between(git, base, head):
    """-> the commits reachable from head and not from base (every commit of head when base is None), oldest first. Raises
    Refused when git's own count of the same range, asked separately, differs."""
    span = [head] if base is None else [f"{base}..{head}"]
    shas = git.read("rev-list", "--reverse", "--topo-order", "--end-of-options", *span).decode("ascii", errors="replace").split()
    counted = git.read("rev-list", "--count", "--end-of-options", *span).decode("ascii", errors="replace").strip()
    if counted != str(len(shas)) or not all(OBJECT_ID.fullmatch(s) for s in shas):
        raise Refused(f"git lists {len(shas)} commit(s) in the range and counts {counted[:12]}")
    return shas


def object_sizes(git, ids):
    """-> {id: (type, size)} from `git cat-file --batch-check`. Raises Refused for an object that is not there."""
    out = git.read("cat-file", "--batch-check", data=("\n".join(ids) + "\n").encode("ascii"))
    sizes, lines = {}, out.decode("ascii", errors="replace").splitlines()
    if len(lines) != len(ids):
        raise Refused(f"git answered for {len(lines)} objects and was asked about {len(ids)}")
    for oid, line in zip(ids, lines):
        parts = line.split()
        if len(parts) != 3 or parts[0] != oid or not parts[2].isdigit():
            raise Refused(f"object {oid[:12]} is not in the repository")
        sizes[oid] = (parts[1], int(parts[2]))
    return sizes


def _batches(ids, sizes, limit):
    batch, total = [], 0
    for oid in ids:
        batch.append(oid)
        total += sizes[oid][1]
        if total >= limit:
            yield batch
            batch, total = [], 0
    if batch:
        yield batch


def _parse_batch(out, batch, sizes):
    pos = 0
    for oid in batch:
        kind, size = sizes[oid]
        head = f"{oid} {kind} {size}\n".encode("ascii")
        body = out[pos + len(head):pos + len(head) + size]
        if out[pos:pos + len(head)] != head or len(body) != size or out[pos + len(head) + size:pos + len(head) + size + 1] != b"\n":
            raise Refused(f"git gave other bytes for object {oid[:12]} than its size says")
        pos += len(head) + size + 1
        yield oid, kind, body
    if pos != len(out):
        raise Refused("git gave more bytes than the objects it was asked for")


def objects(git, ids, batch_bytes=BATCH_BYTES):
    """Yield (id, type, bytes) for each id, in order, read raw by `git cat-file --batch`. The size of every object is asked
    first, separately, and the bytes that arrive must have that size. At the end the ids that came are compared with the ids
    that were asked for."""
    ids, came = list(dict.fromkeys(ids)), []
    if not ids:
        return
    sizes = object_sizes(git, ids)
    for batch in _batches(ids, sizes, batch_bytes):
        out = git.read("cat-file", "--batch", data=("\n".join(batch) + "\n").encode("ascii"))
        for oid, kind, body in _parse_batch(out, batch, sizes):
            came.append(oid)
            yield oid, kind, body
    if came != ids:
        raise Refused(f"{len(came)} objects were read and {len(ids)} were asked for")


def empty_tree(git):
    """The id of the tree with no entry, in this repository's hash: what a commit with no parent is compared with."""
    if git.nothing is None:
        git.nothing = git.read("hash-object", "-t", "tree", os.devnull).decode("ascii", errors="replace").strip()
        if not OBJECT_ID.fullmatch(git.nothing):
            raise Refused("git does not name the empty tree")
    return git.nothing


def listing(git, tree):
    """-> {path bytes: (mode bytes, object id)}: every entry of a commit's or a tree's whole tree that is no folder (`git ls-tree
    -r -t -z`). The folders with nothing in them, which no entry's path names, are kept in git.empty_folders[tree]."""
    if tree in git.trees:
        return git.trees[tree]
    out, found, folders, nothing = git.read("ls-tree", "-r", "-t", "-z", "--full-tree", tree), {}, set(), empty_tree(git)
    for row in out.split(b"\0"):
        if not row:
            continue
        meta, tab, path = row.partition(b"\t")
        parts = meta.split(b" ")
        if not tab or len(parts) != 3:
            raise Refused("git listed a tree in a form this check does not know")
        oid = parts[2].decode("ascii", errors="replace")
        if parts[1] != b"tree":
            found[path] = (parts[0], oid)
        elif oid == nothing:
            folders.add(path)
    if len(git.trees) >= 6:
        old = next(iter(git.trees))
        del git.trees[old], git.empty_folders[old]
    git.trees[tree], git.empty_folders[tree] = found, folders
    return found


def _raw_changes(git, old, new):
    out = git.read("diff-tree", "-r", "-z", "--raw", "--no-renames", "--no-abbrev", "--ignore-submodules=none", old, new)
    parts = out.split(b"\0")
    if parts and parts[-1] == b"":
        parts.pop()
    if len(parts) % 2:
        raise Refused("git listed the changes of a commit in a form this check does not know")
    found = set()
    for meta, path in zip(parts[0::2], parts[1::2]):
        fields = meta.split(b" ")
        if len(fields) != 5 or not meta.startswith(b":") or fields[4][:1] not in (b"A", b"M", b"T", b"D"):
            raise Refused("git listed the changes of a commit in a form this check does not know")
        if fields[4][:1] != b"D":
            found.add((path, fields[1], fields[3].decode("ascii", errors="replace")))
    return found


def changes(git, old, new):
    """-> [(path, mode, object id)], sorted: every entry that tree `new` holds and tree `old` does not hold the same way
    (added, changed, or changed in kind). Asked twice: `git diff-tree --raw` must name exactly the entries in which the two
    whole listings of `git ls-tree` differ, or the answer is refused."""
    found = _raw_changes(git, old, new)
    before, had = listing(git, old), git.empty_folders[old]
    after, has = listing(git, new), git.empty_folders[new]
    if has - had:
        raise Refused(f"{new[:12]} holds an empty folder, whose name is published and stands in no file's path")
    expected = {(path, mode, oid) for path, (mode, oid) in after.items() if before.get(path) != (mode, oid)}
    if found != expected:
        raise Refused(f"git gave two answers about what {new[:12]} changes ({len(found)} and {len(expected)} entries)")
    for path, mode, _oid in found:
        parts = path.split(b"/")
        if b"" in parts or b"." in parts or b".." in parts:
            raise Refused(f"{new[:12]} holds an entry named `.`, `..` or with an empty part, or an absolute path")
        if mode not in MODES:
            raise Refused(f"{new[:12]} holds an entry of a kind this check does not know")
    return sorted(found)


def annotated_tags(git, commits):
    """-> the ids of the annotated tag objects in refs/tags that point at one of `commits`."""
    out = git.read("for-each-ref", "--format=%(objecttype) %(objectname) %(*objectname)", "refs/tags")
    rows = [ln.split() for ln in out.decode("ascii", errors="replace").splitlines()]
    return [r[1] for r in rows if len(r) == 3 and r[0] == "tag" and r[2] in commits]
