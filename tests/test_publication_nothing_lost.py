"""The publication scan drops nothing before it matches: each place where a reader once lost or replaced published text.

A scan that replaces text before the terms are matched is green over a term that everybody can read afterwards. Each test here
plants a MADE-UP term where an earlier version lost it (a block in a message, one byte that is not UTF-8, a wrap at a hyphen, the name
of an empty folder, bytes behind a packed stream ...) and wants a finding or a refusal, in the scan of each commit and in that of the
net difference. The other half wants no false alarm: real signatures, and lines that only look as if they went on.
"""
from __future__ import annotations

import base64
import bz2
import gzip
import importlib.util
import io
import lzma
import os
import pathlib
import random
import shutil
import signal
import struct
import subprocess
import sys
import tarfile
import time
import zipfile
import zlib

import pytest

HERE = pathlib.Path(__file__).resolve().parent


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


B = _load(HERE / "test_leakcheck_published_bytes.py", "_published_bytes_helpers")
R, T, TERM, UMLAUT = B.R, B.T, B.TERM, B.UMLAUT
SCAN = _load(R.REPO / "tools" / "publication_scan.py", "_publication_scan_nothing_lost")
READ = SCAN.READ
WORDS = (TERM + " ").encode() * 20
GZ = gzip.compress(WORDS)
HYPHEN = "glimmer-pond"


def add_rules(tmp_path, *rows):
    """Add rules (pattern, control, name) to the made-up vocabulary of this test."""
    with open(R.private_dir(tmp_path) / "publish-vocabulary.tsv", "a", encoding="utf-8") as fh:
        for pattern, control, name in rows:
            fh.write(f"{pattern}\t{control}\tmade up\t{name}\n")


def unseen(tmp_path, files, **how):
    """-> the modes that were green over `files` (and how): it must be none."""
    s = R.Scratch(tmp_path)
    a, b = s.planted(files, **how)
    runs = dict(zip(("commits", "diff"), R.both_scans(s, a, b)))
    for res in runs.values():
        B.assert_quiet(res, how.get("terms", (TERM,)))
    return [mode for mode, res in runs.items() if res.rc != 1 or res.result not in ("red", "refused")]


def in_process(tmp_path, s, base, head, **options):
    """The report of the scan of base..head in this process, with options of its own."""
    rules, problems = SCAN.load_terms([R.private_dir(tmp_path) / "publish-vocabulary.tsv"])
    assert not problems, problems
    scan = SCAN.Scan(READ.Git(s.path), rules, tmp_path / f"work-{time.monotonic_ns()}", SCAN.Options(**options))
    scan.add_range(base, head)
    return SCAN.result(scan.finish())


# ---- the text of a message is matched as it stands ---------------------------------------------------------------------------------

TAG = b"mergetag object " + b"1" * 40 + b"\n type commit\n tag v1\n tagger a <a@b> 1 +0000\n \n"
BLOCKS = {
    "a message, a line of equal signs in a block": dict(msg=b"Setup\n\n-----BEGIN CONFIG-----\n==== host of " + T + b" ====\n-----END CONFIG-----\n"),
    "a message, an equal sign inside a block that decodes":
        dict(msg=b"x\n\n-----BEGIN PGP SIGNATURE-----\n\naGVsbG8=\n= made for " + T + b"\n-----END PGP SIGNATURE-----\n"),
    "a message, a word that is base64": dict(msg=b"x\n\n-----BEGIN NOTE-----\n\n" + T + b"s\n-----END NOTE-----\n"),
    "a message, a block without an end": dict(msg=b"x\n\n-----BEGIN NOTE-----\n= " + T + b"\n= more\n"),
    "a signature header, an equal sign": dict(extra=b"gpgsig -----BEGIN PGP SIGNATURE-----\n \n aGVsbG8=\n = for " + T + b"\n -----END PGP SIGNATURE-----\n"),
    "a signature header, a checksum that is none": dict(extra=b"gpgsig -----BEGIN PGP SIGNATURE-----\n \n aGVsbG8=\n =flim\n -----END PGP SIGNATURE-----\n"),
    "a signature header, a word that is base64": dict(extra=b"gpgsig -----BEGIN SSH SIGNATURE-----\n " + T + b"s\n -----END SSH SIGNATURE-----\n"),
    "the other signature header": dict(extra=b"gpgsig-sha256 -----BEGIN NOTE-----\n " + T + b"s\n -----END NOTE-----\n"),
    "a merged tag, an equal sign in a block": dict(extra=TAG + b" -----BEGIN CONFIG-----\n = " + T + b"\n -----END CONFIG-----\n"),
    "a header nobody knows": dict(extra=b"x-note -----BEGIN NOTE-----\n " + T + b"s\n -----END NOTE-----\n"),
}


@pytest.mark.parametrize("name", sorted(BLOCKS))
def test_text_in_an_armored_block_is_matched_as_it_stands(tmp_path, name):
    add_rules(tmp_path, ("=flim", "=flim", "made-up-checksum"))
    assert unseen(tmp_path, {}, **BLOCKS[name]) == []


def test_the_text_of_a_tag_is_matched_as_it_stands(tmp_path):
    s = R.Scratch(tmp_path)
    a, _b = s.planted({b"n.txt": b"clean\n"})
    raw = b"object " + a.encode() + b"\ntype commit\ntag v1\ntagger a <a@b> 1 +0000\n\nv1\n-----BEGIN NOTE-----\n= " + T + b"\n-----END NOTE-----\n"
    s.git("update-ref", "refs/tags/v1", s.git("hash-object", "-t", "tag", "-w", "--stdin", "--literally", data=raw))
    B.assert_red(R.run_tool("commits", s, s.base, a))


def _packet(body, old):
    if old:
        return (b"\x88" + bytes([len(body)]) if len(body) < 256 else b"\x89" + struct.pack(">H", len(body))) + body
    if len(body) < 192:
        return b"\xc2" + bytes([len(body)]) + body
    return b"\xc2" + bytes([192 + ((len(body) - 192) >> 8), (len(body) - 192) & 255]) + body


def _armored(label, raw, width, check):
    text = base64.b64encode(raw).decode()
    lines = [text[i:i + width] for i in range(0, len(text), width)]
    if check:
        crc = 0xB704CE
        for byte in raw:
            crc ^= byte << 16
            for _ in range(8):
                crc = ((crc << 1) ^ 0x864CFB) & 0xFFFFFF if crc & 0x800000 else crc << 1
        lines.append("=" + base64.b64encode(crc.to_bytes(3, "big")).decode())
    return [f"-----BEGIN {label}-----"] + ([""] if label.startswith("PGP") else []) + lines + [f"-----END {label}-----", ""]


def _signature(rng, kind, note=b""):
    """The lines of one signature of the form that OpenPGP, SSH or X.509 software writes, around random numbers."""
    if kind.startswith("pgp"):
        body = b"\x04\x00\x01\x08" + struct.pack(">H", len(note)) + note + b"\0\0" + rng.randbytes(rng.choice((70, 260, 516)))
        return _armored("PGP SIGNATURE", _packet(body, kind == "pgp old"), 64, rng.random() < 0.8)
    if kind == "ssh":
        fields = (rng.randbytes(51), b"git", b"", b"sha512", rng.randbytes(rng.choice((83, 404))))
        return _armored("SSH SIGNATURE", b"SSHSIG\0\0\0\x01" + b"".join(struct.pack(">I", len(f)) + f for f in fields), 70, False)
    body = b"\x06\x09\x2a\x86\x48\x86\xf7\x0d\x01\x07\x02" + rng.randbytes(900)
    return _armored("SIGNED MESSAGE", b"\x30\x82" + struct.pack(">H", len(body)) + body, 64, False)


def test_200_real_signatures_give_no_false_alarm_for_short_terms():
    """Short terms, of which the same base64 read as letters would hold many: random letters are nobody's text."""
    rng = random.Random(4)
    terms = ["qzx", "zqj", "vkq", "jxw", "wqv", "kzj", "xvq", "bqk", "gqz", "pzk"]
    rules = [SCAN.Rule(t, t) for t in terms]
    alarms, letters, kinds = 0, 0, ("pgp old", "pgp new", "ssh", "cms")
    for k in range(240):
        lines = _signature(rng, kinds[k % 4])
        raw = b"tree " + b"0" * 40 + b"\ngpgsig " + "\n ".join(lines).encode() + b"\n\nclean\n"
        assert READ.split_object(raw)[0][1][0] == b"gpgsig"
        for _reading, placed in READ.object_readings(raw)[0]:
            alarms += sum(len(SCAN.match(rules, numbered)) for _view, numbered in SCAN.object_views(placed))
        letters += len(SCAN.match(rules, list(enumerate(lines, 1))))
    assert letters > 20, letters                        # the control: read as letters, they do hold such terms
    assert alarms == 0


@pytest.mark.parametrize("kind", ["pgp old", "pgp new", "ssh", "cms"])
def test_what_stands_around_and_inside_a_real_signature_is_matched(kind):
    """The same signature is proven only as a whole: a changed letter, a short line or a note in it, and every line counts again."""
    rng = random.Random(5)
    rules = [SCAN.Rule("term", TERM), SCAN.Rule("umlaut", UMLAUT)]

    def found(lines):
        return [r for _n, r in SCAN.match(rules, list(enumerate(READ.signature_lines(lines), 1)))]
    lines = _signature(rng, kind)
    assert found(lines) == []
    first = 2 if kind.startswith("pgp") else 1
    assert found(lines[:first] + [TERM + "s"] + lines[first:]) and found(lines[:-2] + [TERM + "s"] + lines[-2:])
    assert found(lines[:first] + [TERM + lines[first][len(TERM):]] + lines[first + 1:])
    assert found(lines + [TERM]) and found([TERM] + lines)
    if kind.startswith("pgp"):
        assert found(_signature(rng, kind, note=T)) and found(_signature(rng, kind, note=UMLAUT.encode()))
        assert found(lines[:1] + ["Comment: " + TERM] + lines[1:])


def test_each_part_of_the_proof_of_a_signature_is_needed_by_itself():
    """Letters that spell a term inside base64. They are left out only in a whole signature with full lines and its own checksum."""
    word = TERM + "s"                                                      # 12 letters of base64, 9 bytes
    body = b"\x04" + bytes(6) + base64.b64decode(word * 12) + bytes(50)        # after the 2 bytes of the packet's head: a whole number of letters

    def found(raw, width, check=False, last=None):
        lines = _armored("PGP SIGNATURE", raw, width, check)
        lines = lines if last is None else lines[:-2] + [last] + lines[-2:]
        assert any(word in x or x == last for x in lines)
        return [n for n, _r in SCAN.match([SCAN.Rule("t", f"{TERM}|=flim")], list(enumerate(READ.signature_lines(lines), 1)))]
    whole = _packet(body, old=True)
    assert found(whole, 64) == [] and found(whole, 64, check=True) == []
    assert found(whole, 12)                                                # full lines of 12 letters: anybody's words
    assert found(whole, 64, last="=flim")                                  # a checksum that is not this signature's
    assert found(bytes([0x88, len(body) + 1]) + body, 64) and found(b"\x98" + whole[1:], 64)     # a length or a kind that is none


# ---- an object that is not UTF-8 as a whole ----------------------------------------------------------------------------------------

WHO = (b"Ren\xe9", R.NOREPLY.encode())
ONE_BYTE = {
    "the author's name": dict(msg=("for " + UMLAUT + "\n").encode(), author=WHO),
    "the same message": dict(msg=("for " + UMLAUT + "\n").encode() + b"caf\xe9\n"),
    "the term in latin-1 beside UTF-8": dict(msg=b"for " + UMLAUT.encode("latin-1") + " caf\u00e9\n".encode()),
    "two encoding headers": dict(msg=TERM.encode("cp037") + b"\n", extra=b"encoding UTF-8\nencoding IBM037\n"),
    "the encoding of a merged tag": dict(extra=b"mergetag object " + b"1" * 40 + b"\n type commit\n tag v1\n encoding IBM037\n \n " + TERM.encode("cp037") + b"\n"),
    "a message in UTF-16": dict(msg=("for " + TERM + "\n").encode("utf-16-le")),
}


@pytest.mark.parametrize("name", sorted(ONE_BYTE))
def test_one_byte_that_is_not_utf_8_hides_no_other_text(tmp_path, name):
    assert unseen(tmp_path, {}, terms=(TERM, UMLAUT, "llerzorb"), **ONE_BYTE[name]) == []


def test_a_merged_tags_tagger_is_read_as_name_and_address(tmp_path):
    extra = b"mergetag object " + b"1" * 40 + b"\n type commit\n tag v1\n tagger Quux <widgets> 1 +0000\n \n clean\n"
    assert unseen(tmp_path, {}, extra=extra) == []


def test_a_codec_that_is_none_for_text_is_refused(tmp_path):
    s = R.Scratch(tmp_path)
    a, _b = s.planted({}, extra=b"encoding rot13\n")
    B.assert_refused(R.run_tool("commits", s, s.base, a), "names an encoding that Python does not know")


# ---- a term that wraps at its hyphen, dot, slash or underscore -----------------------------------------------------------------------

JOINED = {
    "a hyphen": (b"made by glimmer-\npond for us\n", HYPHEN), "a hyphen, comment lines": (b"# made by glimmer-\n# pond\n", HYPHEN),
    "a hyphen, string pieces": (b'x = ("made by glimmer-"\n     "pond")\n', HYPHEN), "a hyphen, a list item": (b"* made by glimmer-\n  pond\n", HYPHEN),
    "U+2010": ("made by glimmer\u2010\npond\n".encode(), HYPHEN), "U+2011": ("made by glimmer\u2011\npond\n".encode(), HYPHEN),
    "U+2011 inside a line": ("made by glimmer\u2011pond\n".encode(), HYPHEN), "a soft hyphen": ("made by zorb\u00ad\nlaxcorp\n".encode(), TERM),
    "a dot": (b"see box.\nglimmer.example for it\n", "box.glimmer.example"), "a dot, string pieces": (b'x = ("see box." +\n     "glimmer.example")\n', "box.glimmer.example"),
    "a dot, comment lines": (b"# see box.\n# glimmer.example\n", "box.glimmer.example"),
    "a dot, a backslash": (b"ping box.\\\nglimmer.example\n", "box.glimmer.example"), "a slash": (b"see https://box/\nglimmer/x\n", "box/glimmer"),
    "an underscore": (b"see glimmer_\npond\n", "glimmer_pond"), "behind 500 marks": (b"made by quux\n" + b"#" * 500 + b" widgets\n", "quux widgets"),
    "a word divided by its own hyphen": (b"made by zorblax-\ncorp for us\n", TERM), "its own hyphen, comment lines": (b"# made by zorblax-\n# corp\n", TERM),
    "its own hyphen, U+2010": ("made by zorblax‐\ncorp\n".encode(), TERM), "its own hyphen, U+2011": ("made by zorblax‑\ncorp\n".encode(), TERM),
}


@pytest.mark.parametrize("name", sorted(JOINED))
def test_a_term_that_wraps_without_a_space_is_found(tmp_path, name):
    text, term = JOINED[name]
    add_rules(tmp_path, *((t.replace(".", r"\."), t, "made-up-wrap") for t in (HYPHEN, "box.glimmer.example", "box/glimmer", "glimmer_pond")))
    assert unseen(tmp_path, {b"n.md": text}, terms=(term,)) == []
    (tmp_path / "m").mkdir()
    add_rules(tmp_path / "m", *((t.replace(".", r"\."), t, "made-up-wrap") for t in (HYPHEN, "box.glimmer.example", "box/glimmer", "glimmer_pond")))
    assert unseen(tmp_path / "m", {}, msg=text, terms=(term,)) == []


NOT_ONE_WORD = [
    ["# ---- the section -----", "@pytest.fixture"], ["# a comment that ends.", "@pytest.mark.slow"], ["x = 1  # it ends.", "@pytest.mark.slow"],
    ["The sentence ends.", "who@example.invalid wrote it"], ["# on the same network.", "local x=1"], ["---", "@media.print x"], ["a -", "b@example.invalid"],
    ["// this is about the box.", "local()"],
    ["The app reads this file.", "Local names first"], ['    """It ends here."""', "    local = 1"], ["with empty panels.", "- local names"], ["- by config alone.", "- local names"],
]


@pytest.mark.parametrize("lines", NOT_ONE_WORD, ids=lambda x: x[0])
def test_two_lines_that_are_not_one_word_make_no_address_and_no_host(lines):
    """A rule for any address or any host of a local network must not fire on what only the joining made."""
    rules = [SCAN.Rule("address", r"[\w.+-]+@[\w-]+\.\w+"), SCAN.Rule("host", r"\b[\w-]+\.local\b")]
    alone = {r for _n, r in SCAN.match(rules, list(enumerate(lines, 1)))}
    both = [text for _n, text in READ.joined(lines)]
    assert both, lines
    for text in both:
        hits = {m for rule in rules for m in rule.rx.findall(text)}
        assert all(any(h in line for line in lines) for h in hits), (text, hits, alone)


# ---- the names of folders ------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("where", ["at the top", "in a folder", "in an empty folder", "beside files"])
def test_the_name_of_an_empty_folder_is_not_published_unseen(tmp_path, where):
    s = R.Scratch(tmp_path)
    inner = s.git("mktree", "-z", data=b"").encode()
    row = b"040000 tree " + inner + b"\t" + T + b"\0"
    if where in ("in a folder", "in an empty folder"):
        row = b"040000 tree " + s.git("mktree", "-z", data=row).encode() + (b"\tdocs\0" if where == "in a folder" else b"\tempty\0")
    readme = b"100644 blob " + s.blob(b"clean\n") + b"\tREADME\0"
    if where == "beside files":
        row = b"040000 tree " + s.git("mktree", "-z", data=readme + row).encode() + b"\tdocs\0"
    a = s.commit(None, [s.base], tree=s.git("mktree", "-z", data=readme + row).encode())
    b = s.commit(s.clean, [a])
    for res in R.both_scans(s, a, b):
        B.assert_refused(res, "empty folder")


def test_an_empty_folder_that_was_there_before_stops_nobody(tmp_path):
    s = R.Scratch(tmp_path)
    empty = b"040000 tree " + s.git("mktree", "-z", data=b"").encode() + b"\told\0"
    base, head = (s.commit(None, [s.base], tree=s.git("mktree", "-z", data=b"100644 blob " + s.blob(x) + b"\tREADME\0" + empty).encode()) for x in (b"1\n", b"2\n"))
    head = s.commit(None, [base], tree=s.git("rev-parse", head + "^{tree}").encode())
    res = R.run_tool("commits", s, base, head)
    assert res.rc == 0 and res.result == "green", res.out


# ---- packed content: unpacked or refused, never skipped ------------------------------------------------------------------------------

def _tar(*members, **how):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=how.get("format", tarfile.USTAR_FORMAT)) as t:
        for name, body in members:
            info = tarfile.TarInfo(name)
            info.size = len(body)
            t.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def _bent(data, at, value=None):
    out = bytearray(data)
    out[at] = out[at] ^ 1 if value is None else value
    return bytes(out)


def _chunk(kind, body):
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def _zip_folder():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("clean.txt", "clean")
        info = zipfile.ZipInfo("dir/")
        info.compress_type = zipfile.ZIP_DEFLATED
        z.writestr(info, WORDS)
    return buf.getvalue()


def _zip_of_size_0():
    raw = bytearray(B._zip({"a.txt": WORDS}))
    at = raw.rfind(b"PK\x01\x02")
    raw[at + 16:at + 20] = raw[at + 24:at + 28] = b"\0" * 4
    return bytes(raw)


def _zip_with_a_hidden_tail():
    """A zip whose one member is stored, with more packed bytes than its directory's size says between it and the directory."""
    raw = B._zip({"a.txt": b"clean"}, zipfile.ZIP_STORED)
    at = raw.find(b"PK\x01\x02")
    tail = bytearray(raw[at:])
    end = tail.rfind(b"PK\x05\x06")
    tail[end + 16:end + 20] = struct.pack("<I", at + len(GZ))
    return raw[:at] + GZ + bytes(tail)


def _woff(table=b"clean table padding.", meta=b"", private=b"", packed=False):
    body = zlib.compress(table) if packed else table
    meta_bytes = zlib.compress(meta) if meta else b""
    at_meta = 64 + len(body) + -len(body) % 4
    at_private = at_meta + len(meta_bytes) + -len(meta_bytes) % 4
    data = body.ljust(at_meta - 64, b"\0") + meta_bytes.ljust(at_private - at_meta, b"\0") + private
    head = struct.pack(">4s4sIHHIHHIIIII", b"wOFF", b"\0\1\0\0", 64 + len(data), 1, 0, 100, 1, 0, at_meta if meta else 0, len(meta_bytes), len(meta),
                       at_private if private else 0, len(private))
    return head + b"name" + struct.pack(">IIII", 64, len(body), len(table), 0) + data


def _without_zero(pack):
    """What `pack` makes of a short text with the term, without a zero byte in it."""
    return next(d for d in (pack(b"%d notes for " % k + T + b" and its clean friends, number %d" % (k * 7)) for k in range(20000)) if b"\0" not in d)


def _cut_zlib():
    """A zlib stream that lost its end and that, by chance, reads as UTF-16 text in some other script."""
    packed = (zlib.compress(b"made for " + T + b" and its friends, number %d" % k)[:-3] for k in range(100000))
    return next(z for z in packed if READ.whole_utf16(z))


def _deflate(data):
    packer = zlib.compressobj(9, zlib.DEFLATED, -15)
    return packer.compress(data) + packer.flush()


CLEAN_GZ, CLEAN_TAR = gzip.compress(b"clean"), _tar(("c", b"clean"))
TWO_MEMBERS = _tar(("c", b"clean"), ("a.gz", GZ))
PNG = B._png()
HIDDEN = {
    "a zip behind a gzip": CLEAN_GZ + B._zip({"a.txt": WORDS}), "a bzip2 behind a gzip": CLEAN_GZ + bz2.compress(WORDS),
    "a gzip behind a junk byte": CLEAN_GZ + b"#" + GZ, "a gzip behind a bzip2": bz2.compress(b"clean") + GZ, "a gzip behind an xz": lzma.compress(b"clean") + GZ,
    "a packed stream in the second stream": CLEAN_GZ + gzip.compress(bz2.compress(WORDS)),
    "a second tar behind the first": CLEAN_TAR + _tar(("a.gz", GZ)), "a tar with a damaged second header": _bent(TWO_MEMBERS, 1024 + 148),
    "a tar cut in the second header": TWO_MEMBERS[:1024 + 300], "a tar cut behind its first member": TWO_MEMBERS[:1024],
    "a tar cut in the second member": TWO_MEMBERS[:1536 + 60], "two tars in one gzip": gzip.compress(CLEAN_TAR + _tar(("a.gz", GZ))),
    "bytes behind a tar's member": CLEAN_TAR[:520] + GZ.ljust(504, b"\0") + CLEAN_TAR[1024:],
    "a folder of a tar with content": TWO_MEMBERS[:1024] + _tar(("d", GZ))[:156] + b"5" + _tar(("d", GZ))[157:],
    "a tar without the mark": _tar(("a.gz", GZ), format=tarfile.USTAR_FORMAT)[:257] + b"\0" * 8 + _tar(("a.gz", GZ))[265:],
    "a zip's folder with content": _zip_folder(), "a zip whose directory says size 0": _zip_of_size_0(),
    "two zips in a row": B._zip({"a.txt": WORDS}) + B._zip({"c.txt": b"clean"}), "a gzip between a zip's parts": _zip_with_a_hidden_tail(),
    "a gzip in front of a zip": GZ + B._zip({"c.txt": b"clean"}), "70 KB of text behind a zip": B._zip({"a.txt": WORDS}) + b"x" * 70000,
    "a WOFF's metadata": _woff(meta=b"<metadata><vendor name='" + T + b"'/></metadata>"), "a WOFF's private block": _woff(private=GZ),
    "bytes behind a WOFF": _woff() + GZ, "a WOFF's table in UTF-16": _woff(table=(TERM + " ").encode("utf-16-be") * 9, packed=True),
    "a gzip behind a PNG's end": PNG + GZ, "a PNG with a false length": PNG[:33] + struct.pack(">I", 9 ** 9) + b"tEXtC\0c" + PNG[33:],
    "a PNG cut in its packed text": B._png((b"zTXt", b"C\0\0" + zlib.compress(WORDS)))[:-30], "a PNG's colour profile": B._png((b"iCCP", b"p\0\0" + zlib.compress(WORDS))),
    "a PNG's chunk of its own kind": B._png((b"prVt", GZ)), "a PNG's packed text with a second stream": B._png((b"zTXt", b"C\0\0" + zlib.compress(b"c") + zlib.compress(WORDS))),
    "a gzip behind a GIF's header": b"GIF89a" + b"\0" * 20 + GZ, "a PNG inside an icon": b"\0\0\x01\0\x01\0" + b"\0" * 16 + B._png((b"zTXt", b"C\0\0" + zlib.compress(WORDS))),
    "a gzip inside a font": b"\0\1\0\0" + b"\0" * 20 + GZ, "a zip in the middle of a picture": b"BM" + b"\0" * 30 + B._zip({"a.txt": WORDS}) + b"\0" * 70000,
    "a bare zlib stream": _without_zero(zlib.compress), "a bare deflate stream": _without_zero(_deflate),
    "a bare zlib stream behind a line": b"x\n" + _without_zero(lambda d: zlib.compress(d * 3)),
    "a cut zlib stream that reads as UTF-16": _cut_zlib(),
    "a zlib stream inside a picture": b"GIF89a" + b"\0" * 9 + zlib.compress(WORDS), "a zlib stream in a PNG's own chunk": B._png((b"eXIf", b"MM\0*" + zlib.compress(WORDS))),
    "a PDF behind a newline": b"\n%PDF-1.4\n1 0 obj\nstream\n" + _without_zero(zlib.compress) + b"\nendstream\n",
    "a PDF of plain characters behind a newline": b"\n%PDF-1.4\n1 0 obj\nendobj\n",
}


@pytest.mark.parametrize("name", sorted(HIDDEN))
def test_packed_content_is_read_or_refused_wherever_it_stands(tmp_path, name):
    assert T not in HIDDEN[name]
    assert unseen(tmp_path, {b"a.bin": HIDDEN[name]}) == []


def _wrong_checksum():
    raw = B._zip({"a.txt": b"clean"}, zipfile.ZIP_STORED)
    at = raw.rfind(b"PK\x01\x02")
    return _bent(_bent(raw, at + 16), 14)


def test_a_whole_deflate_stream_is_unpacked_wherever_it_is_taken_for_text():
    """Content that is text by its bytes may be one deflate stream (no mark says so); a text that is none gives nothing."""
    assert READ.members(_deflate(WORDS), "text", READ.Budget()) == [("deflate content", WORDS)]
    assert READ.members(zlib.compress(WORDS, 2), "text", READ.Budget()) == [("zlib content", WORDS)]
    for text in (b"clean text\n", b"x^2 caf\xe9\n", b"", b"s", b"K\n"):
        assert READ.members(text, "text", READ.Budget()) == []
    with pytest.raises(READ.Unreadable, match="after the end"):
        READ.members(zlib.compress(WORDS, 2) + b"more", "text", READ.Budget())


DAMAGED = {
    "a zip member with another checksum": _wrong_checksum(), "a zip member with another name in the directory": _bent(B._zip({"a.txt": b"clean"}), B._zip({"a.txt": b"clean"}).rfind(b"a.txt")),
    "a PNG's damaged colour profile": B._png((b"iCCP", b"p\0\0" + zlib.compress(b"clean" * 9)[:-6])), "a PNG's text packed in another way": B._png((b"zTXt", b"C\0\x01clean")),
    "a PNG's chunk with a wrong checksum": _bent(B._png((b"tEXt", b"C\0clean")), 45), "a cut zlib stream without control characters": b"\x78\x9c" + bytes(range(0xa1, 0xff)),
    "a cut gzip inside a picture": b"GIF89a" + b"\0" * 9 + CLEAN_GZ[:-5], "a WOFF of another size": _woff() + b"\0" * 4,
    "a sparse member of a tar": _tar(("c", b"clean"))[:156] + b"S" + _tar(("c", b"clean"))[157:],
}


@pytest.mark.parametrize("name", sorted(DAMAGED))
def test_clean_content_that_disagrees_with_itself_is_refused(name):
    """No term in it at all: what is damaged cannot be vouched for, whatever can still be read."""
    content = SCAN.Content([SCAN.Rule("term", TERM)], READ.Budget())
    content.read(DAMAGED[name])
    assert content.problems, content.kinds


WHOLE = {
    "two streams and zeros": CLEAN_GZ + b"\0" * 8 + CLEAN_GZ, "a tar of three formats": _tar(("c", b"clean" * 200), ("e", b"")),
    "a tar with a long name": _tar(("n" * 300, b"clean"), format=tarfile.GNU_FORMAT), "a tar with pax records": _tar(("\u00fc" * 150, b"clean"), format=tarfile.PAX_FORMAT),
    "a zip of four methods": None, "a WOFF": _woff(meta=b"<metadata/>", packed=True, table=b"clean \0" * 30), "a PNG with text": B._png((b"tEXt", b"C\0clean")),
    "a PNG with a colour profile": B._png((b"iCCP", b"p\0\0" + zlib.compress(b"\0" * 36 + b"acsp" + b"\0" * 80))), "an icon with a PNG": b"\0\0\x01\0\x01\0" + b"\0" * 16 + PNG,
    "latin-1 text": b"caf\xe9\r\nna\xefve\x0c\n", "a zip behind a picture": PNG + B._zip({"c.txt": b"clean"}),
}


@pytest.mark.parametrize("name", sorted(WHOLE))
def test_packed_content_that_is_whole_is_not_refused(name):
    data = WHOLE[name]
    if data is None:
        buf = io.BytesIO()
        with zipfile.ZipFile(_Pipe(buf), "w") as z:                  # no seeking: the sizes stand behind each member
            for k, method in enumerate((zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA)):
                z.writestr(zipfile.ZipInfo(f"d\u00fc/{k}.txt"), b"clean " * 50, compress_type=method)
            z.writestr("dir/", b"")
        data = buf.getvalue()
        assert b"PK\x07\x08" in data
    content = SCAN.Content([SCAN.Rule("clean", "clean")], READ.Budget())
    content.read(data)
    assert content.problems == [], content.problems


class _Pipe:
    """A file that can only be written forwards, as a zip sent down a pipe is."""

    def __init__(self, buf):
        self.write, self.flush = buf.write, buf.flush


# ---- text inside binary content, and encodings behind each other ---------------------------------------------------------------------

WIDE = {
    "a phrase that wraps in a PNG's plain text": B._png((b"tEXt", b"C\0made by quux\nwidgets")),
    "a phrase that wraps in a PNG's packed text": B._png((b"zTXt", b"C\0\0" + zlib.compress(b"made by quux\nwidgets"))),
    "a phrase that wraps in UTF-16 in a picture": b"BM" + b"\0" * 31 + "made by quux\nwidgets".encode("utf-16-le") + b"\xff" * 9,
    "UTF-16 behind a UTF-8 mark": b"\xef\xbb\xbf" + ("x " + TERM + "\n").encode("utf-16-le"),
    "UTF-32 in a picture, little endian": b"BM" + b"\0" * 30 + ("x " + TERM).encode("utf-32-le"),
    "UTF-32 in a picture, big endian, at an odd place": b"BM" + b"\xff" * 31 + ("x " + TERM).encode("utf-32-be"),
    "UTF-16 big endian behind bytes that look like it": b"\0\1\0\0" + b"\3a\3b\3" + TERM.encode("utf-16-be") + b"\1\1",
    "a latin-1 term behind a UTF-16 mark": b"\xff\xfe" + UMLAUT.encode("latin-1") + b"\n",
}


@pytest.mark.parametrize("name", sorted(WIDE))
def test_text_inside_other_content_is_read_like_any_text(tmp_path, name):
    assert unseen(tmp_path, {b"a.bin": WIDE[name]}, terms=(TERM, UMLAUT, "llerzorb", "quux widgets")) == []


def test_the_text_of_the_pull_request_is_read_in_every_reading(tmp_path):
    s = R.Scratch(tmp_path)
    a, _b = s.planted({b"n.txt": b"clean\n"})
    text = tmp_path / "pr.txt"
    text.write_bytes(b"a title\n\nfor " + UMLAUT.encode("latin-1") + b"\n")
    B.assert_red(R.run_tool("diff", s, s.base, a, "--pr-text", str(text)), terms=(UMLAUT, "llerzorb"))


# ---- held paths ----------------------------------------------------------------------------------------------------------------------

LISTS = {"taken away for a while": b"held/\n", "behind a UTF-8 mark": b"\xef\xbb\xbfheld/\n", "not UTF-8": b"h\xe9ld/\nheld/\n"}


@pytest.mark.parametrize("name", sorted(LISTS))
def test_the_list_of_the_base_holds_for_every_commit(tmp_path, name):
    with_list = {b"README": b"clean\n", b"PUBLISH-EXCLUDE": LISTS[name]}
    s = R.Scratch(tmp_path, base_files=with_list)
    a = s.commit({**with_list, b"PUBLISH-EXCLUDE": b"# none\n"}, [s.base])
    planted = {b"PUBLISH-EXCLUDE": b"# none\n", b"held/secret.txt": b"private content\n", b"h\xe9ld/x": b"c\n"}
    b = s.commit({**with_list, **planted}, [a])
    res = R.run_tool("commits", s, s.base, s.commit(with_list, [b]))
    assert res.rc == 1 and (b, "publish-exclude-path") in {(c, r) for c, _w, r in res.findings}, res.out
    assert "held/" not in res.out, res.out
    assert len([r for _c, _w, r in res.findings if r == "publish-exclude-path"]) == (2 if name == "not UTF-8" else 1), res.findings


def test_an_entry_that_main_got_after_the_branch_left_it_holds_in_both_scans(tmp_path):
    s = R.Scratch(tmp_path)
    tip = s.commit({**s.clean, b"PUBLISH-EXCLUDE": b"held/\n"}, [s.base])
    a = s.commit({**s.clean, b"held/x.txt": b"clean\n"}, [s.base])
    for mode in ("commits", "diff"):
        res = R.run_tool(mode, s, tip, a)
        assert res.rc == 1 and {r for _c, _w, r in res.findings} == {"publish-exclude-path"}, res.out


def test_a_list_of_held_paths_that_is_not_utf_8_text_is_refused(tmp_path):
    s = R.Scratch(tmp_path, base_files={b"README": b"c\n", b"PUBLISH-EXCLUDE": "held/\n".encode("utf-16")})
    a, _b = s.planted({b"held/x": b"clean\n"})
    B.assert_refused(R.run_tool("commits", s, s.base, a), "held paths")


# ---- a pass needs proof: what was read is what was listed -------------------------------------------------------------------------------

REPORTS = {
    "refused, no reason, exit 1": ('{"result": "refused"}', 1), "a bare pass, nothing read": ('{"result": "pass"}', 0),
    "a pass over no commit": ('{"result": "pass", "read": {"commits": 0}, "commits": []}', 0),
    "fewer commits read than listed": ('{"result": "pass", "read": {"commits": 1}, "commits": [{"commit": "1", "parents": [], "findings": []}, '
                                       '{"commit": "2", "parents": [], "findings": []}]}', 0),
    "a pass with a finding in a commit": ('{"result": "pass", "read": {"commits": 1}, "commits": [{"commit": "1", "parents": [], "findings": '
                                          '[{"parent": "-", "where": "x", "rule": "r"}]}]}', 0),
}


@pytest.mark.parametrize("name", sorted(REPORTS))
def test_a_report_that_does_not_vouch_for_what_was_read_is_a_refusal(tmp_path, name):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"n.txt": b"clean\n"})
    tools = tmp_path / "tools"
    shutil.copytree(R.REPO / "tools", tools, ignore=shutil.ignore_patterns("__pycache__"))
    text, code = REPORTS[name]
    (tools / "publication_scan.py").write_text(f"import pathlib, sys\npathlib.Path(sys.argv[sys.argv.index('--report') + 1]).write_text({text!r})\nraise SystemExit({code})\n")
    for mode, tip in (("commits", b), ("diff", a)):
        res = R.run_tool(mode, s, s.base, tip, tool=tools / "leakcheck.py")
        assert res.rc == 1 and res.result == "refused" and "REFUSED" in res.out and "GREEN" not in res.out, res.out


def test_every_object_is_read_when_git_is_asked_in_several_batches(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({**{b"a%d" % k: b"clean %d\n" % k for k in range(5)}, b"z": b"x " + T + b"\n"})
    doc = in_process(tmp_path, s, s.base, b, batch_bytes=10)
    assert [c["commit"] for c in doc["commits"] if c["findings"]] == [a] and doc["read"]["commits"] == 2, doc
    assert len(list(READ._batches([str(k) for k in range(6)], {str(k): ("blob", 6) for k in range(6)}, 10))) == 3


def test_objects_that_do_not_all_come_are_a_refusal(tmp_path, monkeypatch):
    """Both checks, each by itself: the reader compares the ids that came with the ids it was asked for, and so does the scan."""
    s = R.Scratch(tmp_path)
    _a, b = s.planted({b"n1": b"clean 1\n", b"n2": b"clean 2\n"})
    whole, batches = READ.objects, READ._batches
    monkeypatch.setattr(READ, "_batches", lambda *given: list(batches(*given))[:1])
    with pytest.raises(READ.Refused, match="were asked for"):
        in_process(tmp_path, s, s.base, b, batch_bytes=1)
    monkeypatch.setattr(READ, "_batches", batches)
    monkeypatch.setattr(READ, "objects", lambda git, ids, *more: list(whole(git, ids, *more))[:1 if len(ids) == 2 and more else None])
    with pytest.raises(READ.Refused, match="were to be read"):
        in_process(tmp_path, s, s.base, b)


# ---- terms and exceptions never come from the tree that is judged -------------------------------------------------------------------------

@pytest.mark.parametrize("folder", ["private", "Private"])
def test_a_private_folder_that_the_judged_tree_tracks_is_refused(tmp_path, folder):
    s = R.Scratch(tmp_path)
    plant = b"x " + T + b"\n"
    note = f"n.txt\t{s.blob(plant).decode()}\tread\n".encode()
    a = s.commit({**s.clean, b"n.txt": plant, folder.encode() + b"/publication-exceptions.tsv": note}, [s.base])
    s.git("update-ref", "refs/heads/main", a)
    s.git("reset", "-q", "--hard")
    here = s.path / "private"
    here.mkdir(exist_ok=True)
    for f in R.private_dir(tmp_path).iterdir():
        shutil.copy(f, here / f.name)
    (here / "publication-exceptions.tsv").write_bytes(note)
    for args in (["commits", "--base", s.base], ["diff", "--base", s.base], ["tree"], ["commits", "--base", s.base, "--private-dir", str(here)]):
        p = subprocess.run([sys.executable, "-I", str(R.LEAKCHECK), args[0], "--repo", str(s.path), *args[1:]], env=s.env, capture_output=True, text=True, timeout=120)
        assert p.returncode == 1 and "REFUSED" in p.stdout and "never come from the tree" in p.stdout and "GREEN" not in p.stdout, p.stdout + p.stderr


def test_a_private_folder_inside_the_repository_that_nothing_tracks_is_used(tmp_path):
    s = R.Scratch(tmp_path)
    a, _b = s.planted({b"n.txt": b"clean\n"})
    shutil.copytree(R.private_dir(tmp_path), s.path / "private")
    p = subprocess.run([sys.executable, "-I", str(R.LEAKCHECK), "commits", "--repo", str(s.path), "--base", s.base, "--head", a], env=s.env,
                       capture_output=True, text=True, timeout=120)
    assert p.returncode == 0 and "GREEN" in p.stdout, p.stdout + p.stderr


# ---- the scan ends with the process that started it ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("how", [signal.SIGTERM, signal.SIGKILL], ids=["asked to end", "killed"])
def test_the_scan_and_its_git_end_when_the_caller_ends(tmp_path, how):
    s = R.Scratch(tmp_path)
    a, _b = s.planted({b"n.txt": b"clean\n"})
    note = tmp_path / "git-is-running"
    slow = B._fake_git(tmp_path, "waits", B._has("diff-tree") + f' echo "$$ $PPID" > "{note}"; exec sleep 60; fi')
    p = subprocess.Popen([sys.executable, "-I", str(R.LEAKCHECK), "commits", "--repo", str(s.path), "--base", s.base, "--head", a, "--private-dir",
                          str(R.private_dir(tmp_path))], env={**s.env, "PATH": f"{slow}{os.pathsep}{s.env['PATH']}"}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    started = []
    try:
        started = [int(x) for x in _wait_for(lambda: note.exists() and note.read_text().split(), 30)]
        p.send_signal(how)
        p.wait(timeout=20)
        assert _wait_for(lambda: not any(_alive(x) for x in started), 10), started
    finally:
        for number in [x for x in started if _alive(x)]:
            os.kill(number, signal.SIGKILL)
        p.kill()
        p.wait()


def _wait_for(what, limit):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        got = what()
        if got:
            return got
        time.sleep(0.05)
    return what() or []


def _alive(number):
    p = subprocess.run(["ps", "-o", "stat=", "-p", str(number)], capture_output=True, text=True)
    return bool(p.stdout.strip()) and not p.stdout.strip().startswith("Z")


# ---- pictures: the pixels are not read as text, the rest is; honest files are not refused ------------------------------------------

def _content(data):
    content = SCAN.Content([SCAN.Rule("term", TERM)], READ.Budget())
    content.read(data)
    return content


IDAT = _chunk(b"IDAT", zlib.compress(b"\0\0"))
STORED_IDAT = b"\x78\x01\x01\x10\x00\xef\xff\x00" + T + b"AAAA"           # a stored deflate block: the pixels hold the letters
SIGNED_PNG = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", b"\0\0\0\1\0\0\0\1\x08\0\0\0\0")
TEXT_IN_A_PNG = {
    "tEXt before IDAT": SIGNED_PNG + _chunk(b"tEXt", b"k\0" + T) + IDAT + _chunk(b"IEND", b""),
    "tEXt after IDAT": SIGNED_PNG + IDAT + _chunk(b"tEXt", b"k\0" + T) + _chunk(b"IEND", b""),
    "zTXt": SIGNED_PNG + _chunk(b"zTXt", b"k\0\0" + zlib.compress(T)) + IDAT + _chunk(b"IEND", b""),
    "iTXt plain": SIGNED_PNG + _chunk(b"iTXt", b"k\0\0\0en\0kw\0" + T) + IDAT + _chunk(b"IEND", b""),
    "iTXt compressed": SIGNED_PNG + _chunk(b"iTXt", b"k\0\1\0en\0kw\0" + zlib.compress(T)) + IDAT + _chunk(b"IEND", b""),
    "iTXt language": SIGNED_PNG + _chunk(b"iTXt", b"k\0\0\0" + T + b"\0kw\0x") + IDAT + _chunk(b"IEND", b""),
    "eXIf": SIGNED_PNG + _chunk(b"eXIf", b"MM\0*\0\0\0\x08" + T) + IDAT + _chunk(b"IEND", b""),
    "unknown chunk": SIGNED_PNG + _chunk(b"prVW", b"\0\0" + T) + IDAT + _chunk(b"IEND", b""),
    "iCCP": SIGNED_PNG + _chunk(b"iCCP", b"p\0\0" + zlib.compress(T * 3)) + IDAT + _chunk(b"IEND", b""),
    "keyword of tEXt": SIGNED_PNG + _chunk(b"tEXt", T + b"\0x") + IDAT + _chunk(b"IEND", b""),
    "keyword of zTXt": SIGNED_PNG + _chunk(b"zTXt", T + b"\0\0" + zlib.compress(b"x")) + IDAT + _chunk(b"IEND", b""),
    "after IEND": SIGNED_PNG + IDAT + _chunk(b"IEND", b"") + T,
    "after IEND, as a chunk of pixels": SIGNED_PNG + IDAT + _chunk(b"IEND", b"") + _chunk(b"IDAT", T),
    "after a cut IDAT": SIGNED_PNG + IDAT[:-4] + T,
    "tEXt after an fdAT": SIGNED_PNG + IDAT + _chunk(b"fdAT", b"\0\0\0\1" + zlib.compress(b"\0")) + _chunk(b"tEXt", b"k\0" + T) + _chunk(b"IEND", b""),
}


@pytest.mark.parametrize("name", sorted(TEXT_IN_A_PNG))
def test_every_part_of_a_png_but_its_pixels_is_read_as_text(name):
    """Its chunks, their keywords and kinds, and any bytes after the end are text that the rule meets (a damaged one is refused too)."""
    content = _content(TEXT_IN_A_PNG[name])
    assert content.hits, content.problems
    if name.startswith("after"):
        assert content.problems, content.kinds


def test_the_kind_of_an_unknown_chunk_is_read_as_text():
    content = _content(SIGNED_PNG + _chunk(b"zoRB", b"\0\1") + IDAT + _chunk(b"IEND", b""))
    rule = SCAN.Rule("kind", "zoRB")
    assert any(rule.rx.search(text) for _r, text in READ.texts(READ.without_pixels(SIGNED_PNG + _chunk(b"zoRB", b"\0\1") + IDAT)))
    assert content.problems == []


@pytest.mark.parametrize("kind", [b"IDAT", b"fdAT"])
def test_the_pixels_of_a_png_make_no_finding(kind):
    """Letters that stand in the packed pixels (here a stored deflate block) are the picture, not a text: no finding, no refusal."""
    pixels = STORED_IDAT if kind == b"IDAT" else b"\0\0\0\1" + STORED_IDAT
    png = SIGNED_PNG + (IDAT if kind == b"fdAT" else b"") + _chunk(kind, pixels) + _chunk(b"IEND", b"")
    content = _content(png)
    assert content.hits == [] and content.problems == [], (content.hits, content.problems)
    assert T in png and T not in READ.without_pixels(png)
    first = len(IDAT) - 12 if kind == b"fdAT" else 0                     # an animation's first frame stands in an IDAT
    assert READ.without_pixels(png).endswith(_chunk(b"IEND", b"")) and len(READ.without_pixels(png)) == len(png) - len(pixels) - first


def test_what_stands_around_the_pixels_is_kept_byte_for_byte():
    """Only the bodies of IDAT and fdAT go; the length, kind and checksum of each, every other chunk, and the bytes after IEND stay."""
    png = SIGNED_PNG + _chunk(b"IDAT", STORED_IDAT) + _chunk(b"tEXt", b"k\0v") + _chunk(b"IEND", b"") + b"tail"
    cut = READ.without_pixels(png)
    assert cut == png.replace(STORED_IDAT, b"")
    assert READ.without_pixels(SIGNED_PNG + b"\0\0\0\x50IDAT" + STORED_IDAT) == SIGNED_PNG + b"\0\0\0\x50IDAT" + STORED_IDAT   # cut short: all kept
    assert READ.without_pixels(b"not a png " + T) == b"not a png " + T


def _noisy_png(seed=3, size=16):
    rnd = random.Random(seed)
    raw = b"".join(b"\0" + bytes(rnd.randrange(256) for _ in range(size * 3)) for _ in range(size))
    head = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
    return head + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")


def _icon(png):
    return struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", 16, 16, 0, 0, 1, 32, len(png), 22) + png


def _tiff_deflate(pixels):
    """A small TIFF whose one strip is packed with deflate (zlib), as image programs write it."""
    strip = zlib.compress(pixels)
    entries = [(256, 3, 1, 8), (257, 3, 1, 8), (258, 3, 1, 8), (259, 3, 1, 8), (262, 3, 1, 1), (273, 4, 1, 8), (277, 3, 1, 1), (279, 4, 1, len(strip))]
    ifd = struct.pack("<H", len(entries)) + b"".join(struct.pack("<HHII", *e) for e in entries) + b"\0\0\0\0"
    return b"II*\0" + struct.pack("<I", 8 + len(strip)) + strip + ifd


APPLEDOUBLE = (b"\0\5\x16\7\0\2\0\0Mac OS X        \0\2\0\0\0\x09\0\0\0\x32\0\0\0\x0e\0\0\0\2\0\0\0\x40\0\0\0\x10"
               + b"\0" * 12 + b"ATTR\0\0\0\0\0\0\0\x40" + b"\0" * 22)


def _pax_tar(value, name="a.txt", body=b"clean"):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as t:
        info = tarfile.TarInfo(name)
        info.size, info.pax_headers = len(body), {"SCHILY.xattr.com.example.note": value, "LIBARCHIVE.xattr.com.example.note": "AQIAgQ"}
        t.addfile(info, io.BytesIO(body))
    return buf.getvalue()


HONEST = {
    "a PNG inside an icon, with noisy pixels": _icon(_noisy_png()),
    "two PNGs inside an icon": struct.pack("<HHH", 0, 1, 2) + b"\0" * 32 + _noisy_png(4) + _noisy_png(5),
    "a TIFF with deflate": _tiff_deflate(bytes(random.Random(7).randrange(256) for _ in range(192)) + b"\0" * 8),
    "a PNG chunk of an unknown kind with a binary body": B._png((b"prVW", b"\0\1\2\3" * 8)),
    "a PNG chunk of an unknown kind, zeros": B._png((b"mkTS", b"\0\0\1\x80" + b"\0" * 20)),
    "a zip made on a Mac": B._zip({"src/a.txt": b"clean\n", "__MACOSX/src/._a.txt": APPLEDOUBLE}),
    "an AppleDouble file of its own": APPLEDOUBLE,
    "a tar made on a Mac": _tar(("._a.txt", APPLEDOUBLE), ("a.txt", b"clean\n")),
    "a tar with binary extended attributes": _pax_tar("\x01\x02\x00\x81\rIG\xea\xce\xa76"),
    "a gzip of a tar made on a Mac": gzip.compress(_pax_tar("\x01\x00", name="._a.txt", body=APPLEDOUBLE)),
}


@pytest.mark.parametrize("name", sorted(HONEST))
def test_an_honest_picture_or_archive_is_not_refused(name):
    content = _content(HONEST[name])
    assert content.problems == [], content.problems
    assert content.hits == [], content.hits


def test_a_png_inside_other_content_is_not_walked_again_for_zlib():
    """The pixels of a PNG inside an icon were walked with the PNG; the chance marks in them are not unpacked a second time."""
    png = _noisy_png()
    found = READ.members(_icon(png), "ico", READ.Budget())
    assert [label for label, _b in found if label.startswith("zlib content")] == [], [label for label, _b in found]
    beside = _icon(png) + zlib.compress(WORDS)                    # a stream after the PNG is still found and read
    assert any(T in body for _l, body in READ.members(beside, "ico", READ.Budget()))


def test_what_a_chance_mark_finds_is_read_as_runs_of_characters_and_never_as_a_file():
    """A zlib stream inside a picture: its bytes are read as runs, its kind is not asked (no refusal), and its text still meets the rule."""
    for data in (_tiff_deflate(b"\0\1\2\3" * 40), b"GIF89a" + b"\0" * 9 + zlib.compress(b"\0\x7f" + bytes(range(1, 30)))):
        content = _content(data)
        assert content.problems == [] and "runs of characters" in content.kinds, (content.problems, content.kinds)
    found = READ.members(b"GIF89a" + b"\0" * 9 + zlib.compress(b"\0\1" + WORDS), "gif", READ.Budget())
    assert [type(body) for _l, body in found] == [READ.Runs]


HIDDEN_IN_HONEST = {
    "a TIFF with deflate": _tiff_deflate(b"\0\1" * 30 + T + b"\0" * 9),
    "a PNG chunk of an unknown kind": B._png((b"prVW", b"\0\1\2\3" + T + b"\0")),
    "a PNG chunk of an unknown kind, packed": B._png((b"prVW", b"\0\1" + zlib.compress(WORDS))),
    "a PNG chunk of an unknown kind, gzip at its start": B._png((b"prVW", GZ + b"\0")),
    "a PNG chunk of an unknown kind, a bare deflate stream": B._png((b"prVW", _without_zero(_deflate))),
    "an AppleDouble file": APPLEDOUBLE + T + b"\0",
    "an AppleDouble member of a zip": B._zip({"__MACOSX/._a.txt": APPLEDOUBLE + T}),
    "an AppleDouble member with a gzip": B._zip({"__MACOSX/._a.txt": APPLEDOUBLE + GZ}),
    "a binary extended attribute of a tar": _pax_tar("\x01\x00 " + TERM),
    "a PNG behind the PNG of an icon": _icon(_noisy_png()) + B._png((b"tEXt", b"k\0" + T)),
}


@pytest.mark.parametrize("name", sorted(HIDDEN_IN_HONEST))
def test_a_term_in_an_honest_picture_or_archive_is_still_found(name):
    content = _content(HIDDEN_IN_HONEST[name])
    assert content.hits or content.problems, content.kinds
    assert content.hits, content.problems


def test_a_pax_header_is_known_only_when_its_records_add_up():
    assert READ.is_pax(b"30 mtime=1796440708.062533892\n10 a=\x01\x00\x02\x03\n")
    for bad in (b"31 mtime=1796440708.062533892\n", b"30 mtime=1796440708.062533892", b"9 a=b\n", b"x a=b\n", b"6 ab\n\n", b""):
        assert not READ.is_pax(bad), bad
    with pytest.raises(READ.Unreadable):
        READ.kind_of(b"31 mtime=1796440708.06253389\x00\n")


# ---- a new list item is not joined to the line above ----------------------------------------------------------------------------------

LIST_ITEMS = [
    ("- **a**: see the record.", "- **internal state**"), ("* see the record.", "* internal state"), ("+ see the record.", "+ **internal** state"),
    ("1. see the record.", "2. internal state"), ("see the record.", "  10. internal state"), ("- see the record.", "  - **internal state**"),
    ("* **b** see the record.", "  * **internal** state"),
]


@pytest.mark.parametrize("lines", LIST_ITEMS, ids=lambda x: x[1])
def test_a_new_list_item_is_not_joined_without_a_space(lines):
    texts = [text for _n, text in READ.joined(list(lines))]
    assert texts and all("record. " in text for text in texts), texts
    assert not [m for text in texts for m in SCAN.Rule("suffix", r"\.internal\b").rx.findall(text)], texts


def test_the_line_after_a_list_item_still_joins():
    """Only the start of an item is a new one: a line that goes on inside the item, or a comment, still joins."""
    assert "- see box.glimmer.example" in [t for _n, t in READ.joined(["- see box.", "  glimmer.example"])]
    assert "# see box.glimmer.example" in [t for _n, t in READ.joined(["# see box.", "# glimmer.example"])]


@pytest.mark.parametrize("hyphen", ["-", "‐", "‑"])
def test_a_word_divided_by_its_own_hyphen_is_read_without_it(hyphen):
    texts = [t for _n, t in READ.joined([f"made by zorblax{hyphen}", "corp for us"])]
    assert "made by zorblaxcorp for us" in texts and f"made by zorblax{hyphen}corp for us" in texts, texts
    assert not [t for _n, t in READ.joined(["a -", "corp"]) if "acorp" in t or "-corp" in t]
    assert not [t for _n, t in READ.joined(["see box/", "corp"]) if "boxcorp" in t]
