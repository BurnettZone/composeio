"""The leak check reads what a merge publishes, byte for byte: `tools/leakcheck.py commits` and `diff`.

A merge into a public repository publishes every commit of the change for good. Each case here plants a MADE-UP term in one
place that a push can carry (a file with a space in its name, a line after a form feed, a zip, a header of the commit object,
two words on two lines ...) in one commit and takes it back in the next. The scan of each commit and the scan of the net
difference of the planting commit must both be red, and nothing that is printed or reported may hold the term.

The cases follow a review of the earlier scan, which rebuilt the added text from a patch and lost each of these. Their order
is the review's: text the scan said it read and did not; published text nothing decoded; what a log would show; fail closed.
"""
from __future__ import annotations

import bz2
import gzip
import importlib.util
import io
import lzma
import os
import pathlib
import shutil
import struct
import subprocess
import sys
import tarfile
import zipfile
import zlib

import pytest

HERE = pathlib.Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("_composeio_leakcheck_repo", HERE / "_leakcheck_repo.py")
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)
T, TERM, PHRASE, UMLAUT = R.T, R.TERM, R.PHRASE, R.UMLAUT
LINE = b"x " + T + b"\n"
LINK, EXEC, SUB = b"120000", b"100755", b"160000"


def assert_red(res, at=None, terms=(TERM,)):
    """The run is red, at commit `at` when given, and says nothing that holds a planted term."""
    assert res.rc == 1, res.out
    assert res.result == "red", res.out
    assert res.findings, res.out
    if at:
        assert any(c == at for c, _w, _r in res.findings), res.out
    assert_quiet(res, terms)


def assert_quiet(res, terms=(TERM,)):
    """Nothing printed or reported holds a planted term, a traceback, or a line that a workflow would take for a command."""
    assert not res.shows(*terms), res.out
    assert "Traceback" not in res.out, res.out
    assert not [ln for ln in res.out.splitlines() if ln.startswith(("::", "##["))], res.out


def assert_refused(res, must_say):
    assert res.rc == 1, res.out
    assert res.result == "refused", res.out
    assert "REFUSED" in res.out and must_say in res.out, res.out
    assert "GREEN" not in res.out and "RESULT: green" not in res.out, res.out
    assert_quiet(res)


def planted_both_red(tmp_path, files, terms=(TERM,), base_files=None, **how):
    s = R.Scratch(tmp_path, base_files=base_files)
    a, b = s.planted(files, **how)
    each, net = R.both_scans(s, a, b)
    assert_red(each, at=a, terms=terms)
    assert_red(net, terms=terms)
    return s, a, each, net


# ---- controls: the instrument can say green, and red -------------------------------------------------------------------------

def test_a_clean_change_is_green_in_both_scans_and_says_what_it_read(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"n.txt": b"clean\n", b"my notes.txt": b"clean too\n"})
    each, net = R.both_scans(s, a, b)
    assert each.rc == 0 and each.result == "green", each.out
    assert net.rc == 0 and net.result == "green", net.out
    assert "2 of 2 commit(s)" in each.out and "kinds read" in each.out and "text" in each.out, each.out


def test_a_plain_planted_term_is_red_in_both_scans(tmp_path):
    planted_both_red(tmp_path, {b"n.txt": LINE})


# ---- P1-A 1 to 8: plain text that was reported as read ----------------------------------------------------------------------

FF_CASES = {
    "a space in the name": {b"my notes.txt": LINE},
    "a space in a folder": {b"my dir/notes.txt": LINE},
    "a link whose name has a space": {b"l k": (LINK, b"../" + T)},
    "a lone CR": {b"n.txt": b"progress 1\rname " + T + b"\n"},
    "old Mac line ends": {b"n.txt": b"one\rtwo " + T + b"\rthree\r"},
    "a form feed": {b"n.txt": b"one\x0ctwo " + T + b"\n"},
    "a vertical tab": {b"n.txt": b"one\x0btwo " + T + b"\n"},
    "a record separator": {b"n.txt": b"one\x1etwo " + T + b"\n"},
    "U+0085": {b"n.txt": "one\u0085two ".encode() + T + b"\n"},
    "U+2028": {b"n.json": "one\u2028two ".encode() + T + b"\n"},
    "U+2029": {b"n.json": "one\u2029two ".encode() + T + b"\n"},
    "CR LF": {b"n.txt": b"one\r\ntwo " + T + b"\r\n"},
    "a line that begins with two plus signs": {b"n.md": b"++ a list item\n" + T + b"\n"},
    "the term on a line that begins with two plus signs": {b"n.md": b"++ " + T + b"\n"},
    "a C increment before it": {b"n.c": b"clean\n++ i;\nclean\nname " + T + b"\n"},
    "two names that differ by case": {b"notes.TXT": LINE, b"notes.txt": b"clean\n"},
    "two names that are one after normalising": {"caf\u00e9.txt".encode(): LINE, "cafe\u0301.txt".encode(): b"clean\n"},
    "U+2028 in the name": {"n\u2028m.txt".encode(): LINE},
    "U+0085 in the name": {"n\u0085m.txt".encode(): LINE},
    "a file with the old tool's message name": {b"_leakcheck_pr/commit-message.txt": LINE},
    "a file with the old tool's identity name": {b"_leakcheck_pr/commit-identity.txt": LINE},
    "a file with the old tool's messages name": {b"_leakcheck_pr/commit-messages.txt": LINE},
    "the exclude file beside a file named as its scanned copy": {b"PUBLISH-EXCLUDE": b"held/   # " + T + b"\n", b"PUBLISH-EXCLUDE.scanned": b"clean\n"},
    "files named as the scan folder's own": {b"raw/b000001": LINE, b"views/v000001": b"clean\n", b"raw/paths": b"clean\n"},
    "tools/pre-commit": {b"tools/pre-commit": LINE},
    "a NUL after 8000 bytes of text": {b"n.txt": b"a\n" * 5000 + b"\0" + T + b"\n"},
    "a name that is not UTF-8": {b"n\xff.txt": LINE},
    "a newline in the name": {b"n\nm.txt": LINE},
    "a tab in the name": {b"n\tm.txt": LINE},
    "a quote in the name": {b'n"m.txt': LINE},
    "a name that begins with a dash": {b"-n.txt": LINE},
    "a name like an option": {b"--output=x y": LINE},
    "a name that is not ASCII": {"n\u00e9.txt".encode(): LINE},
    "a link target": {b"l": (LINK, b"../" + T)},
    "an executable file": {b"run": (EXEC, LINE)},
    "the address of a submodule": {b".gitmodules": b'[submodule "a"]\n\tpath = a\n\turl = https://' + T + b"/a\n", b"a": (SUB, b"1" * 40)},
    "the name of a submodule": {T: (SUB, b"1" * 40)},
    "attributes of the change that switch the difference off": {b".gitattributes": b"*.txt -diff\n", b"n.txt": LINE},
    "a file under a dot folder": {b".github/notes.txt": LINE},
    "a term after 70 KiB of a binary file": {b"a.bmp": b"BM" + b"\0" * 70000 + T},
    "a term at the end of a line of 20000 characters": {b"n.txt": b"a" * 20000 + b" " + T + b"\n"},
    "a term in the second of two far changes": {b"n.txt": b"clean\n" * 400 + LINE},
}


@pytest.mark.parametrize("name", sorted(FF_CASES))
def test_text_in_a_file_or_a_name_is_read(tmp_path, name):
    planted_both_red(tmp_path, FF_CASES[name])


def test_a_change_to_a_file_whose_name_has_a_space_is_read(tmp_path):
    planted_both_red(tmp_path, {b"a b.txt": b"one\n" + T + b"\n"}, base_files={b"a b.txt": b"one\n", b"README": b"c\n"})


def test_a_file_renamed_to_a_name_with_a_space_and_edited_is_read(tmp_path):
    s = R.Scratch(tmp_path)
    body = b"".join(b"line %d\n" % i for i in range(50))
    a = s.commit({**s.clean, b"f": body}, [s.base])
    b = s.commit({**s.clean, b"g h": body + T + b"\n"}, [a])
    z = s.commit(s.clean, [b])
    assert_red(R.run_tool("commits", s, s.base, z), at=b)


def test_the_guard_file_is_scanned_when_a_change_touches_it_and_a_person_is_told(tmp_path):
    s, _a, each, net = planted_both_red(tmp_path, {b"tools/disclosure_guard.py": LINE})
    for res in (each, net):
        assert "tools/disclosure_guard.py" in res.out and "a person must read" in res.out, res.out


def test_the_guard_file_is_red_at_its_own_control_lines_until_the_exceptions_file_names_that_exact_version(tmp_path):
    s = R.Scratch(tmp_path)
    guard = (R.REPO / "tools" / "disclosure_guard.py").read_bytes()
    a, b = s.planted({b"tools/disclosure_guard.py": guard, b"copy.py": guard})
    each, _net = R.both_scans(s, a, b)
    assert each.rc == 1 and each.result == "red" and "a person must read" in each.out, each.out
    exceptions = R.private_dir(tmp_path) / "publication-exceptions.tsv"
    exceptions.write_text(f"tools/disclosure_guard.py\t{s.blob(guard).decode()}\tread by a person\n")
    each, net = R.both_scans(s, a, b)
    for res in (each, net):
        assert res.rc == 1 and res.result == "red", res.out                 # the same bytes under another name are not excepted
        assert all("copy.py" in w for _c, w, _r in res.findings), res.findings
        assert "exception used" in res.out and "a person must read" in res.out, res.out
    a, b = s.planted({b"tools/disclosure_guard.py": guard})
    each, net = R.both_scans(s, a, b)
    for res in (each, net):
        assert res.rc == 0 and res.result == "green" and "a person must read" in res.out, res.out
    a, b = s.planted({b"tools/disclosure_guard.py": guard + b"# one more line\n"})
    assert R.run_tool("commits", s, s.base, b).rc == 1                       # another version has another id
    exceptions.write_text("tools/disclosure_guard.py\tnot-an-id\n")
    assert_refused(R.run_tool("commits", s, s.base, b), "exceptions file")


def test_a_change_that_does_not_touch_the_guard_file_says_nothing_about_it(tmp_path):
    s = R.Scratch(tmp_path, base_files={b"README": b"c\n", b"tools/disclosure_guard.py": b"clean\n"})
    a, b = s.planted({b"n.txt": b"clean\n"})
    each, _net = R.both_scans(s, a, b)
    assert each.rc == 0 and "a person must read" not in each.out, each.out


# ---- P1-B 9: the whole commit object ------------------------------------------------------------------------------------------

HEADERS = {
    "a merged tag's text": b"mergetag object " + b"1" * 40 + b"\n type commit\n tag v1\n tagger a <a@b> 1 +0000\n \n release for " + T + b"\n",
    "a signature's comment": b"gpgsig -----BEGIN PGP SIGNATURE-----\n Comment: " + T + b"\n \n AAAA\n -----END PGP SIGNATURE-----\n",
    "a header nobody knows": b"x-note " + T + b"\n",
    "the name of a header nobody knows": T + b" a value\n",
    "a continuation line of a header nobody knows": b"x-note first\n " + T + b"\n",
}


@pytest.mark.parametrize("name", sorted(HEADERS))
def test_every_header_of_a_commit_is_read(tmp_path, name):
    planted_both_red(tmp_path, {}, extra=HEADERS[name])


def test_an_encoding_that_python_does_not_know_is_refused_and_its_name_is_still_read(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({}, extra=b"encoding " + T + b"\n")
    each, net = R.both_scans(s, a, b)
    for res in (each, net):
        assert res.rc == 1 and res.result in ("red", "refused"), res.out
        assert "encoding" in res.out and "REFUSED" in res.out, res.out
        assert_quiet(res)
    s2 = R.Scratch(tmp_path, name="clean-unknown")
    a, b = s2.planted({}, extra=b"encoding x-no-such-codec\n")
    assert_refused(R.run_tool("commits", s2, s2.base, b), "encoding")


MESSAGES = {
    "a message": dict(msg=b"hi " + T + b"\n"),
    "a message without a last line end": dict(msg=b"hi " + T),
    "a message with CR and NUL": dict(msg=b"hi\r\0x " + T + b"\n"),
    "the third line of a message": dict(msg=b"subject\n\nbody " + T + b"\n"),
    "a message in UTF-7": dict(msg=b"+AHoAbwByAGIAbABhAHgAYwBvAHIAcA-\n", extra=b"encoding UTF-7\n"),
    "a message in EBCDIC": dict(msg=TERM.encode("cp037") + b"\n", extra=b"encoding IBM037\n"),
    "author name": dict(author=(T, R.NOREPLY.encode())),
    "author address": dict(author=(b"a", T + b"@" + R.NOREPLY_DOMAIN.encode())),      # passes the noreply rule: only the term scan can turn it red
    "committer name": dict(committer=(T, R.NOREPLY.encode())),
    "committer address": dict(committer=(b"a", T + b"@" + R.NOREPLY_DOMAIN.encode())),      # passes the noreply rule: only the term scan can turn it red
}


@pytest.mark.parametrize("name", sorted(MESSAGES))
def test_the_message_and_the_names_of_a_commit_are_read(tmp_path, name):
    _s, _a, each, _net = planted_both_red(tmp_path, {}, **MESSAGES[name])
    if name.startswith(("author", "committer")):
        assert any(w.startswith(name) for _c, w, _r in each.findings), each.findings


LATIN1 = {
    "a latin-1 message that says so": dict(msg=UMLAUT.encode("latin-1") + b"\n", extra=b"encoding ISO-8859-1\n"),
    "a latin-1 message that does not say so": dict(msg=UMLAUT.encode("latin-1") + b"\n"),
    "a latin-1 author name": dict(author=(UMLAUT.encode("latin-1"), R.NOREPLY.encode())),
    "a latin-1 author name that says so": dict(author=(UMLAUT.encode("latin-1"), R.NOREPLY.encode()), extra=b"encoding ISO-8859-1\n"),
}


@pytest.mark.parametrize("name", sorted(LATIN1))
def test_a_commit_in_another_encoding_is_decoded(tmp_path, name):
    planted_both_red(tmp_path, {}, terms=(UMLAUT, "llerzorb"), **LATIN1[name])


def test_a_merge_of_a_signed_tag_made_with_plain_git_is_read(tmp_path):
    s = R.Scratch(tmp_path)
    who = dict(GIT_AUTHOR_NAME="a", GIT_AUTHOR_EMAIL=R.NOREPLY, GIT_COMMITTER_NAME="a", GIT_COMMITTER_EMAIL=R.NOREPLY)
    env = {**s.env, **who}
    s.git("update-ref", "refs/heads/main", s.base)
    s.git("reset", "-q", "--hard", env=env)
    s.git("checkout", "-q", "-b", "side", env=env)
    (s.path / "side.txt").write_text("clean\n")
    s.git("add", "side.txt", env=env)
    s.git("commit", "-q", "-m", "clean", env=env)
    s.git("tag", "-a", "-m", "release for " + TERM, "v1", env=env)
    s.git("checkout", "-q", "main", env=env)
    s.git("merge", "-q", "--no-ff", "-m", "clean merge", "v1", env=env)
    head = s.git("rev-parse", "HEAD")
    for mode in ("commits", "diff"):
        res = R.run_tool(mode, s, s.base, head)
        assert_red(res)
        assert any("tag" in w for _c, w, _r in res.findings), res.findings


# ---- P1-B 10 and 11: other encodings, packed content ---------------------------------------------------------------------------

def _png(*chunks):
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", b"\0\0\0\1\0\0\0\1\x08\0\0\0\0") + b"".join(chunk(k, b) for k, b in chunks) + chunk(b"IEND", b"")


def _zip(members, method=zipfile.ZIP_DEFLATED):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as z:
        for name, body in members.items():
            z.writestr(name, body)
    return buf.getvalue()


def _tar(members):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as t:
        for name, body in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            t.addfile(info, io.BytesIO(body))
    return buf.getvalue()


WORDS = (TERM + " ").encode() * 9
PACKED = {
    "UTF-16 with a mark": {b"n.txt": ("x " + TERM).encode("utf-16")},
    "UTF-16 big endian with a mark": {b"n.txt": b"\xfe\xff" + ("x " + TERM).encode("utf-16-be")},
    "UTF-32 with a mark": {b"n.txt": ("x " + TERM).encode("utf-32")},
    "UTF-16 without a mark": {b"n.txt": ("a line\nx " + TERM + "\n").encode("utf-16-le")},
    "UTF-16 inside a binary file": {b"a.bmp": b"BM" + b"\0\xff" * 20 + TERM.encode("utf-16-le") + b"\xff\xfe\x01"},
    "UTF-16 big endian at an odd place in a binary file": {b"a.bmp": b"BM" + b"\xff" * 21 + TERM.encode("utf-16-be") + b"\xff\0\0\0" * 8},
    "latin-1 text with an ASCII term": {b"n.txt": b"caf\xe9 " + T + b"\n"},
    "a zip, deflated": {b"a.zip": _zip({"a.txt": WORDS})},
    "a zip, bzip2 inside": {b"a.zip": _zip({"a.txt": WORDS}, zipfile.ZIP_BZIP2)},
    "a zip, lzma inside": {b"a.zip": _zip({"a.txt": WORDS}, zipfile.ZIP_LZMA)},
    "a zip under another name": {b"a.docx": _zip({"word/document.xml": b"<w:t>" + WORDS + b"</w:t>"})},
    "the name of a zip member": {b"a.zip": _zip({TERM + ".txt": b"clean " * 40})},
    "a zip after other bytes": {b"a.png": _png() + _zip({"a.txt": WORDS})},
    "a zip in a zip": {b"a.zip": _zip({"in.zip": _zip({"a.txt": WORDS})})},
    "gzip": {b"a.gz": gzip.compress(WORDS)},
    "two gzip streams, the term in the second": {b"a.gz": gzip.compress(b"clean " * 30) + gzip.compress(WORDS)},
    "bzip2": {b"a.bz2": bz2.compress(WORDS)},
    "xz": {b"a.xz": lzma.compress(WORDS)},
    "tar": {b"a.tar": _tar({"a.txt": WORDS})},
    "the name of a tar member": {b"a.tar": _tar({TERM + ".txt": b"clean"})},
    "tar in gzip": {b"a.tgz": gzip.compress(_tar({"a.txt": WORDS}))},
    "a zip in a tar in gzip": {b"a.tgz": gzip.compress(_tar({"a.zip": _zip({"a.txt": WORDS})}))},
    "a PNG's tEXt": {b"a.png": _png((b"tEXt", b"Comment\0" + T))},
    "a PNG's zTXt": {b"a.png": _png((b"zTXt", b"Comment\0\0" + zlib.compress(T * 5)))},
    "a PNG's packed iTXt": {b"a.png": _png((b"iTXt", b"Comment\0\x01\0\0\0" + zlib.compress(T * 5)))},
    "UTF-16 text in a zip": {b"a.zip": _zip({"a.txt": ("x " + TERM).encode("utf-16")})},
}


@pytest.mark.parametrize("name", sorted(PACKED))
def test_another_encoding_and_packed_content_are_read(tmp_path, name):
    planted_both_red(tmp_path, PACKED[name])


def test_a_latin_1_term_in_a_binary_file_is_read(tmp_path):
    planted_both_red(tmp_path, {b"a.bmp": b"BM\0\xff " + UMLAUT.encode("latin-1") + b"\n" + b"\0" * 30}, terms=(UMLAUT, "llerzorb"))


def test_a_term_in_a_file_with_a_zero_byte_of_no_known_format_is_red_and_the_format_is_refused(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"n.bin": b"\0\xff " + T + b"\n"})
    each, net = R.both_scans(s, a, b)
    for res in (each, net):
        assert_red(res)
        assert "REFUSED" in res.out and "zero byte" in res.out, res.out


def _encrypted_zip():
    """A zip whose one member has the `encrypted` flag set (the standard library cannot write one; the flag is what is read)."""
    raw = bytearray(_zip({"a.txt": b"clean " * 20}, zipfile.ZIP_STORED))
    local, central = raw.find(b"PK\x03\x04"), raw.find(b"PK\x01\x02")
    raw[local + 6] |= 1
    raw[central + 8] |= 1
    return bytes(raw)


def _nested(levels):
    data = _zip({"a.txt": b"clean " * 20})
    for _ in range(levels):
        data = _zip({"in.zip": data}, zipfile.ZIP_STORED)
    return data


UNREADABLE = {
    "a gzip that is cut short": ({b"a.gz": gzip.compress(b"clean " * 400)[:-20]}, "ends before its stream"),
    "an encrypted zip": ({b"a.zip": _encrypted_zip()}, "encrypted"),
    "a zip four levels deep": ({b"a.zip": _nested(3)}, "deeper"),
    "a zip that is damaged": ({b"a.zip": _zip({"a.txt": b"clean " * 200})[:60] + b"\0" * 40 + _zip({"a.txt": b"clean " * 200})[100:]}, "cannot be unpacked"),
    "a PNG whose packed text is damaged": ({b"a.png": _png((b"zTXt", b"Comment\0\0" + b"\xff" * 20))}, "cannot be unpacked"),
    "a 7z file": ({b"a.7z": b"7z\xbc\xaf\x27\x1c\0\x04" + b"\0" * 40}, "format"),
    "a PDF": ({b"a.pdf": b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n"}, "format"),
    "a file with a zero byte and no known format": ({b"a.bin": b"\0\1\2\3 clean \xff\xfe"}, "zero byte"),
}


@pytest.mark.parametrize("name", sorted(UNREADABLE))
def test_content_that_cannot_be_read_is_refused_with_the_number_of_its_path(tmp_path, name):
    files, must_say = UNREADABLE[name]
    s = R.Scratch(tmp_path)
    a, b = s.planted(files)
    each, net = R.both_scans(s, a, b)
    for res in (each, net):
        assert_refused(res, must_say)
        assert "path #" in res.out, res.out


def test_three_levels_of_packing_are_read_and_the_kinds_are_listed(tmp_path):
    s, _a, each, _net = planted_both_red(tmp_path, {b"a.zip": _zip({"in.zip": _zip({"in.gz": gzip.compress(WORDS)})})})
    assert "zip" in each.out and "gzip" in each.out, each.out


# ---- P1-B 12: a term of several words that wraps ------------------------------------------------------------------------------

WRAPPED = {
    "two lines of a file": dict(files={b"n.md": b"made by Quux\nWidgets for us\n"}),
    "two comment lines": dict(files={b"n.py": b"# made by Quux\n#   Widgets for us\n"}),
    "two lines of a quoted mail": dict(files={b"n.txt": b"> made by Quux\n> Widgets for us\n"}),
    "two string pieces": dict(files={b"n.py": b'x = ("made by Quux "\n     "Widgets for us")\n'}),
    "two lines with CR LF": dict(files={b"n.md": b"made by Quux\r\nWidgets for us\r\n"}),
    "two lines of a message": dict(files={}, msg=b"made by Quux\nWidgets for us\n"),
    "an author's name and address": dict(files={}, author=(b"Quux", b"widgets")),
    "a committer's name and address": dict(files={}, committer=(b"Quux", b"widgets")),
    "two lines of UTF-16 text": dict(files={b"n.txt": "made by Quux\nWidgets\n".encode("utf-16")}),
}


@pytest.mark.parametrize("name", sorted(WRAPPED))
def test_a_term_of_two_words_over_a_line_end_is_found(tmp_path, name):
    how = dict(WRAPPED[name])
    planted_both_red(tmp_path, how.pop("files"), terms=(PHRASE,), **how)


def test_a_term_wrapped_in_the_text_of_the_pull_request_is_found(tmp_path):
    s = R.Scratch(tmp_path)
    a, _b = s.planted({b"n.txt": b"clean\n"})
    text = tmp_path / "pr.txt"
    text.write_text("a title\n\nmade by Quux\nWidgets for us\n")
    assert_red(R.run_tool("diff", s, s.base, a, "--pr-text", str(text)), terms=(PHRASE,))


OTHER_FORMS = {
    "a decomposed letter": ("mu\u0308llerzorb", (UMLAUT, "llerzorb")),
    "full-width letters": ("".join(chr(ord(c) + 0xfee0) for c in TERM), (TERM,)),
    "a zero-width space inside": (TERM[:4] + "\u200b" + TERM[4:], (TERM,)),
    "a soft hyphen inside": (TERM[:4] + "\u00ad" + TERM[4:], (TERM,)),
}


@pytest.mark.parametrize("name", sorted(OTHER_FORMS))
def test_a_term_written_with_other_code_points_is_found(tmp_path, name):
    text, terms = OTHER_FORMS[name]
    planted_both_red(tmp_path, {b"n.txt": ("x " + text + "\n").encode()}, terms=terms)
    sub = tmp_path / "message"
    sub.mkdir()
    planted_both_red(sub, {}, terms=terms, msg=("x " + text + "\n").encode())


# ---- P2 13: what a public log would show ----------------------------------------------------------------------------------------

def test_a_path_under_an_excluded_prefix_is_never_printed(tmp_path):
    base = {b"PUBLISH-EXCLUDE": b"held/   # reason\n", b"README": b"c\n"}
    s = R.Scratch(tmp_path, base_files=base)
    a, b = s.planted({b"held/" + T + b".txt": b"clean\n", b"held/other.txt": b"clean\n"})
    each, net = R.both_scans(s, a, b)
    for res in (each, net):
        assert_red(res)
        assert "publish-exclude-path" in res.out and "held/other" not in res.out + res.text, res.out


def test_a_path_that_matches_a_rule_is_never_printed_and_other_findings_in_that_file_do_not_print_it(tmp_path):
    s, _a, each, net = planted_both_red(tmp_path, {b"docs/" + T + b"/notes.txt": b"clean\nnames flimflamhost\n"})
    for res in (each, net):
        assert "made-up-host" in res.out and "path #" in res.out, res.out
        assert "notes.txt" not in res.out + res.text, res.out


def test_a_finding_names_the_path_its_number_the_line_and_the_rule(tmp_path):
    s, a, each, net = planted_both_red(tmp_path, {b"docs/notes.txt": b"clean\n" + LINE})
    assert any(c == a and "docs/notes.txt:2" in w and "path #" in w and r == "made-up-term" for c, w, r in each.findings), each.findings
    assert any("docs/notes.txt:2" in w and r == "made-up-term" for _c, w, r in net.findings), net.findings
    assert f"commit {a[:12]}" in each.out and "docs/notes.txt:2" in each.out and "[made-up-term]" in each.out, each.out


def test_a_change_cannot_take_its_path_out_of_the_exclude_file_and_add_it_in_one_commit(tmp_path):
    base = {b"PUBLISH-EXCLUDE": b"held/   # reason\n", b"README": b"c\n"}
    s = R.Scratch(tmp_path, base_files=base)
    a = s.commit({b"PUBLISH-EXCLUDE": b"# nothing is held any more\n", b"README": b"c\n", b"held/notes.txt": b"clean\n"}, [s.base])
    each, net = R.run_tool("commits", s, s.base, a), R.run_tool("diff", s, s.base, a)
    for res in (each, net):
        assert_red(res)
        assert any(r == "publish-exclude-path" for _c, _w, r in res.findings) and "held/notes" not in res.out, res.out


def test_a_term_that_is_not_ascii_in_a_name_is_found_in_utf_8_and_in_latin_1(tmp_path):
    for k, name in enumerate((("docs/" + UMLAUT + ".txt").encode(), b"docs/" + UMLAUT.encode("latin-1") + b".txt")):
        sub = tmp_path / f"name{k}"
        sub.mkdir()
        planted_both_red(sub, {name: b"clean\n"}, terms=(UMLAUT, "llerzorb"))


NAMES_THAT_BROKE_A_FILE_SYSTEM = {
    "a file and a folder that differ by case": {b"A": b"c\n", b"a/" + T + b".txt": b"c\n"},
    "a folder and a file that differ by case": {T.upper() + b"/x": b"c\n", T: b"c\n"},
    "a name of 255 bytes": {T + b"a" * 244: b"c\n"},
    "a path of 1100 bytes": {b"/".join([b"d" * 200] * 5) + b"/" + T + b"/x": b"c\n"},
    "a submodule with a quote in its name": {b'"' + T: (SUB, b"1" * 40)},
    "a file named as the old tool's folder": {b"_leakcheck_pr": b"c\n", b"n.txt": LINE},
    "a folder named as the old tool's message file": {b"_leakcheck_pr/commit-message.txt/x": b"c\n", b"n.txt": LINE},
}


@pytest.mark.parametrize("name", sorted(NAMES_THAT_BROKE_A_FILE_SYSTEM))
def test_no_name_of_the_change_reaches_the_file_system_or_the_log(tmp_path, name):
    planted_both_red(tmp_path, NAMES_THAT_BROKE_A_FILE_SYSTEM[name])


def test_a_name_with_a_line_of_its_own_prints_no_workflow_command(tmp_path):
    base = {b"PUBLISH-EXCLUDE": b"held/   # why\n", b"README": b"c\n"}
    s = R.Scratch(tmp_path, base_files=base)
    a, b = s.planted({b"held/a\n::stop-commands::x": b"c\n", b"n\n::error::y.txt": LINE, b"m\r##[error]z.txt": LINE})
    each, net = R.both_scans(s, a, b)
    for res in (each, net):
        assert_red(res)
        assert "::stop-commands::" not in res.out and "::error::" not in res.out, res.out


def test_a_report_that_cannot_be_written_is_a_sentence_and_not_green(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"n.txt": b"clean\n"})
    for mode, head in (("commits", b), ("diff", a)):
        p = subprocess.run([sys.executable, "-I", str(R.LEAKCHECK), mode, "--repo", str(s.path), "--base", s.base, "--head", head,
                            "--private-dir", str(R.private_dir(tmp_path)), "--report", str(tmp_path / "no-such-folder" / "r.json")],
                           capture_output=True, text=True, env=s.env, timeout=120)
        assert p.returncode == 1 and "Traceback" not in p.stdout + p.stderr, p.stdout + p.stderr
        assert "REFUSED" in p.stdout and "report" in p.stdout, p.stdout


# ---- P2 14: names that climb out ------------------------------------------------------------------------------------------------

ENTRY_NAMES = {"two dots": b"..", "one dot": b".", "a folder named two dots": b"../x", "a middle part of two dots": b"a/../b"}


@pytest.mark.parametrize("name", sorted(ENTRY_NAMES))
def test_an_entry_named_dot_or_two_dots_is_refused(tmp_path, name):
    s = R.Scratch(tmp_path)
    a, b = s.planted({ENTRY_NAMES[name]: b"c\n"})
    each, net = R.both_scans(s, a, b)
    for res in (each, net):
        assert_refused(res, "entry named")


def test_a_tree_that_climbs_out_writes_nothing_outside_the_work_folder(tmp_path):
    s = R.Scratch(tmp_path)
    inner = s.tree({b"escaped.txt": LINE})
    for _ in range(3):
        inner = s.git("mktree", data=b"040000 tree " + inner + b"\t..\n").encode()
    head = s.commit(None, [s.base], tree=inner)
    res = R.run_tool("commits", s, s.base, head, "--keep")
    assert res.rc == 1 and res.result in ("red", "refused") and "entry named" in res.out, res.out
    assert not list(tmp_path.rglob("escaped.txt"))
    assert_quiet(res)


# ---- P2 15: the count does not prove reading --------------------------------------------------------------------------------------

def _fake_git(tmp_path, name, body):
    """A `git` that runs `body` (bash; "$@" is the command line) and otherwise the real one."""
    folder = tmp_path / ("bin-" + name)
    folder.mkdir()
    real = shutil.which("git")
    (folder / "git").write_text(f'#!/bin/bash\nREAL="{real}"\n{body}\nexec "$REAL" "$@"\n')
    os.chmod(folder / "git", 0o755)
    return folder


def _has(word):
    return f'for x in "$@"; do if [ "$x" = {word} ]; then HIT=1; fi; done; if [ -n "$HIT" ]; then'


LYING_GIT = {
    "the list of changes is empty": _has("diff-tree") + " exit 0; fi",
    "the list of changes is cut short": _has("diff-tree") + ' "$REAL" "$@" | head -c 60; exit 0; fi',
    "the list of a tree is empty": _has("ls-tree") + " exit 0; fi",
    "the objects are cut short": _has("--batch") + ' "$REAL" "$@" | head -c 300; exit 0; fi',
    "the objects are empty": _has("--batch") + " exit 0; fi",
    "the sizes are wrong": _has("--batch-check") + ' "$REAL" "$@" | sed -e "s/ blob [0-9]*/ blob 1/"; exit 0; fi',
    "the count of commits is one less": _has("--count") + ' echo 1; exit 0; fi',
    "git is killed": _has("diff-tree") + " kill -9 $$; fi",
}


@pytest.mark.parametrize("name", sorted(LYING_GIT))
def test_a_git_that_answers_less_than_the_commit_holds_is_a_refusal(tmp_path, name):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"f.txt": LINE})
    fake = _fake_git(tmp_path, "lying", LYING_GIT[name])
    env = {**s.env, "PATH": f"{fake}{os.pathsep}{s.env['PATH']}"}
    res = R.run_tool("commits", s, s.base, b, env=env)
    assert res.rc == 1 and res.result in ("refused", "red"), res.out
    assert "GREEN" not in res.out, res.out
    assert_quiet(res)


def test_a_git_that_only_warns_changes_nothing(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"f.txt": LINE})
    fake = _fake_git(tmp_path, "warns", 'echo "warning: something" >&2')
    assert_red(R.run_tool("commits", s, s.base, b, env={**s.env, "PATH": f"{fake}{os.pathsep}{s.env['PATH']}"}), at=a)


# ---- P2 16 and decided point 8: what git is told to read ------------------------------------------------------------------------

def test_a_replace_ref_on_the_commit_or_on_the_blob_hides_nothing(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"f": LINE})
    clean = s.commit({**s.clean, b"f": b"clean\n"}, [s.base])
    s.git("replace", a, clean)
    s.git("replace", s.blob(LINE).decode(), s.blob(b"clean\n").decode())
    each, net = R.both_scans(s, a, b)
    assert_red(each, at=a)
    assert_red(net)


def test_a_grafts_file_is_a_refusal(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"f": LINE})
    (s.path / ".git" / "info").mkdir(exist_ok=True)
    (s.path / ".git" / "info" / "grafts").write_text(f"{b} {s.base}\n")
    each, net = R.both_scans(s, a, b)
    assert_refused(each, "grafts")
    assert net.rc == 1 and "grafts" in net.out, net.out


def test_a_shallow_file_is_a_refusal(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"f": b"clean\n"})
    (s.path / ".git" / "shallow").write_text(b + "\n")
    each, net = R.both_scans(s, a, b)
    assert_refused(each, "shallow")
    assert net.rc == 1 and "shallow" in net.out, net.out


def test_the_name_of_a_zip_member_is_read_in_its_own_encoding(tmp_path):
    """A zip's older names are cp437, where this letter is the byte 0x81: no reading of the raw bytes (UTF-8, latin-1, UTF-16)
    gives it, so the name is found only when the zip's own list of names is read."""
    plain = R.UMLAUT.replace("\u00fc", "X").encode("ascii")
    data = _zip({f"{plain.decode()}.txt": b"clean\n"})
    assert data.count(plain) == 2                                            # the member's own header and the zip's directory
    _s, _a, each, net = planted_both_red(tmp_path, {b"a.zip": data.replace(plain, R.UMLAUT.encode("cp437"))})
    for res in (each, net):
        assert {r for _c, _w, r in res.findings} == {"made-up-umlaut"}, res.findings


def test_a_partial_clone_is_a_refusal_even_with_its_source_there(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"f": b"clean\n"})
    s.git("update-ref", "refs/heads/main", b)
    s.git("config", "uploadpack.allowFilter", "true")
    clone = tmp_path / "partial"
    p = subprocess.run(["git", "clone", "-q", "--no-local", "--filter=blob:none", s.path.as_uri(), str(clone)], env=s.env, capture_output=True, timeout=120)
    assert p.returncode == 0, p.stderr
    s.path = clone
    each, net = R.both_scans(s, a, b)
    assert_refused(each, "partial")
    assert net.rc == 1 and "partial" in net.out, net.out


@pytest.mark.parametrize("missing", ["blob", "commit", "tree"])
def test_an_object_that_is_not_there_is_a_refusal(tmp_path, missing):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"f": LINE})
    oid = {"blob": s.blob(LINE).decode(), "commit": a, "tree": s.git("rev-parse", a + "^{tree}")}[missing]
    os.unlink(s.path / ".git" / "objects" / oid[:2] / oid[2:])
    res = R.run_tool("commits", s, s.base, b)
    assert res.rc == 1 and res.result == "refused" and "GREEN" not in res.out, res.out
    assert_quiet(res)


SETTINGS = [("diff.external", "/usr/bin/true"), ("diff.noprefix", "true"), ("core.quotePath", "true"), ("diff.renames", "copies"),
            ("diff.ignoreSubmodules", "all"), ("core.bigFileThreshold", "1"), ("diff.orderFile", "/dev/null"), ("color.ui", "always")]


@pytest.mark.parametrize("key,value", SETTINGS)
def test_a_setting_of_the_repository_does_not_alter_what_is_read(tmp_path, key, value):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"d/n.txt": b"c\n" + LINE, T: (SUB, b"1" * 40)})
    s.git("config", key, value)
    each, net = R.both_scans(s, a, b)
    assert_red(each, at=a)
    assert_red(net)
    assert sum(1 for c, _w, _r in each.findings if c == a) >= 2, each.findings


def test_a_setting_of_the_machine_or_of_the_environment_does_not_alter_what_is_read(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"n.txt": LINE})
    config = tmp_path / "machine.gitconfig"
    config.write_text('[diff]\n\texternal = /usr/bin/true\n[diff "q"]\n\ttextconv = true\n\tbinary = true\n')
    (s.path / ".git" / "info").mkdir(exist_ok=True)
    (s.path / ".git" / "info" / "attributes").write_text("*.txt diff=q filter=q -text\n")
    env = {**s.env, "GIT_CONFIG_GLOBAL": str(config), "GIT_EXTERNAL_DIFF": "/usr/bin/true", "GIT_DIFF_OPTS": "-u9", "LC_ALL": "C",
           "GIT_GRAFT_FILE": str(tmp_path / "none"), "GIT_DIR": str(tmp_path / "not-a-repository")}
    assert_red(R.run_tool("commits", s, s.base, b, env=env), at=a)
    assert_red(R.run_tool("diff", s, s.base, a, env=env))


def test_attributes_in_the_base_and_a_text_conversion_do_not_alter_what_is_read(tmp_path):
    s = R.Scratch(tmp_path, base_files={b".gitattributes": b"*.txt -diff export-ignore diff=q\n", b"README": b"c\n"})
    s.git("config", "diff.q.textconv", "true")
    s.git("config", "diff.q.binary", "true")
    a, b = s.planted({b"n.txt": LINE})
    s.git("update-ref", "refs/heads/main", s.base)
    s.git("reset", "-q", "--hard")
    each, net = R.both_scans(s, a, b)
    assert_red(each, at=a)
    assert_red(net)


# ---- P3 19 and decided point 10: time limits ---------------------------------------------------------------------------------

def test_a_git_that_does_not_answer_in_time_is_a_refusal(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"n.txt": b"clean\n"})
    fake = _fake_git(tmp_path, "slow", _has("diff-tree") + " sleep 30; fi")
    env = {**s.env, "PATH": f"{fake}{os.pathsep}{s.env['PATH']}", "COMPOSEIO_LEAKCHECK_GIT_SECONDS": "2"}
    assert_refused(R.run_tool("commits", s, s.base, b, env=env), "did not answer within 2 s")


def test_a_scan_that_does_not_answer_in_time_is_a_refusal(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"n.txt": b"clean\n"})
    tools = tmp_path / "tools"
    shutil.copytree(R.REPO / "tools", tools, ignore=shutil.ignore_patterns("__pycache__"))
    (tools / "publication_scan.py").write_text("import time\ntime.sleep(30)\n")
    env = {**s.env, "COMPOSEIO_LEAKCHECK_SCAN_SECONDS": "2"}
    for mode, head in (("commits", b), ("diff", a)):
        assert_refused(R.run_tool(mode, s, s.base, head, env=env, tool=tools / "leakcheck.py"), "did not answer within 2 s")


SCANS_THAT_LIE = {
    "it exits 0 and writes no report": "raise SystemExit(0)\n",
    "it exits 0 and its report says refused": "REPORT.write_text('{\"result\": \"refused\", \"refusals\": [\"x\"], \"commits\": [], \"findings\": []}')\n",
    "it exits 1 and its report says pass": "REPORT.write_text('{\"result\": \"pass\", \"refusals\": [], \"commits\": [], \"findings\": []}')\nraise SystemExit(1)\n",
    "it says pass with a finding counted": "REPORT.write_text('{\"result\": \"pass\", \"findings_count\": 1, \"refusals\": [], \"commits\": [], \"findings\": []}')\n",
}


@pytest.mark.parametrize("name", sorted(SCANS_THAT_LIE))
def test_a_scan_whose_exit_code_and_report_disagree_is_a_refusal(tmp_path, name):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"n.txt": b"clean\n"})
    tools = tmp_path / "tools"
    shutil.copytree(R.REPO / "tools", tools, ignore=shutil.ignore_patterns("__pycache__"))
    head = "import pathlib, sys\nREPORT = pathlib.Path(sys.argv[sys.argv.index('--report') + 1])\n"
    (tools / "publication_scan.py").write_text(head + SCANS_THAT_LIE[name])
    for mode, tip in (("commits", b), ("diff", a)):
        res = R.run_tool(mode, s, s.base, tip, tool=tools / "leakcheck.py")
        assert res.rc == 1 and res.result == "refused" and "GREEN" not in res.out, res.out


def test_a_time_limit_that_is_no_number_stops_the_run(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"n.txt": b"clean\n"})
    for name in ("COMPOSEIO_LEAKCHECK_GIT_SECONDS", "COMPOSEIO_LEAKCHECK_SCAN_SECONDS"):
        for value in ("soon", "0", "-5"):
            res = R.run_tool("commits", s, s.base, b, env={**s.env, name: value})
            assert res.rc == 2 and "COULD NOT RUN" in res.out and "GREEN" not in res.out, res.out


# ---- the shape of the history ----------------------------------------------------------------------------------------------------

def test_the_third_parent_of_a_merge_is_read(tmp_path):
    s = R.Scratch(tmp_path)
    sides = [s.commit({**s.clean, b"f%d" % i: b"c\n"}, [s.base], when=b"170000000%d" % i) for i in range(3)]
    files = {**s.clean, b"f0": b"c\n", b"f1": b"c\n", b"f2": b"c\n" + T + b"\n"}
    merge = s.commit(files, sides)
    end = s.commit(s.clean, [merge])
    res = R.run_tool("commits", s, s.base, end)
    assert_red(res, at=merge)
    doc = next(c for c in res.doc["commits"] if c["commit"] == merge)
    assert len({f["parent"] for f in doc["findings"]}) == 3, doc


def test_a_merge_with_the_same_parent_twice_and_a_second_first_commit_are_read(tmp_path):
    s = R.Scratch(tmp_path)
    twice = s.commit({**s.clean, b"f0": T + b"\n"}, [s.base, s.base])
    assert_red(R.run_tool("commits", s, s.base, s.commit(s.clean, [twice])), at=twice)
    root = s.commit({b"o": LINE}, [])
    tip = s.commit({b"o": b"clean\n"}, [root])
    merge = s.commit({**s.clean, b"o": b"clean\n"}, [s.base, tip])
    assert_red(R.run_tool("commits", s, s.base, merge), at=root)


def test_timestamps_that_lie_do_not_change_what_is_read(tmp_path):
    s = R.Scratch(tmp_path)
    prev, planted = s.base, None
    for i in range(12):
        prev = s.commit({**s.clean, b"f": (LINE if i == 3 else b"c%d\n" % i)}, [prev], when=b"%d" % (1 if i % 2 else 4000000000))
        planted = prev if i == 3 else planted
    res = R.run_tool("commits", s, s.base, prev)
    assert_red(res, at=planted)
    assert "12 of 12 commit(s)" in res.out, res.out


def test_a_type_change_is_read_both_ways_and_a_deletion_of_public_text_is_green(tmp_path):
    s = R.Scratch(tmp_path)
    a = s.commit({**s.clean, b"f": b"c\n"}, [s.base])
    b = s.commit({**s.clean, b"f": (LINK, b"/x/" + T)}, [a])
    c = s.commit({**s.clean, b"f": b"c\n" + T + b"\n"}, [b])
    z = s.commit(s.clean, [c])
    res = R.run_tool("commits", s, s.base, z)
    assert_red(res)
    assert {x for x, _w, _r in res.findings} == {b, c}, res.findings
    gone = R.run_tool("commits", s, c, z)
    assert gone.rc == 0 and gone.result == "green", gone.out


# ---- GitHub's own merge commits ---------------------------------------------------------------------------------------------------

GITHUB = (b"GitHub", R.GITHUB_ADDRESS.encode())


def _merge(s, **how):
    side = s.commit({**s.clean, b"f": b"c\n"}, [s.base])
    return s.commit({**s.clean, b"f": b"c\n"}, [s.base, side], **how)


def test_the_committer_that_github_writes_on_a_merge_is_allowed(tmp_path):
    s = R.Scratch(tmp_path)
    res = R.run_tool("commits", s, s.base, _merge(s, committer=GITHUB))
    assert res.rc == 0 and res.result == "green", res.out


WIDER = {
    "the same pair as the author": dict(author=GITHUB),
    "the address with another name": dict(committer=(b"GitHub Inc", GITHUB[1])),
    "the name in another case": dict(committer=(b"github", GITHUB[1])),
}


@pytest.mark.parametrize("name", sorted(WIDER))
def test_nothing_wider_than_that_committer_is_allowed(tmp_path, name):
    s = R.Scratch(tmp_path)
    merge = _merge(s, **WIDER[name])
    res = R.run_tool("commits", s, s.base, merge)
    assert res.rc == 1 and res.result == "red", res.out
    assert any(r == "made-up-address" for _c, _w, r in res.findings), res.findings


def test_that_committer_on_a_commit_with_one_parent_is_looked_at(tmp_path):
    s = R.Scratch(tmp_path)
    a, _b = s.planted({b"n.txt": b"clean\n"}, committer=GITHUB)
    res = R.run_tool("commits", s, s.base, a)
    assert res.rc == 1 and any(w.startswith("committer address") for _c, w, _r in res.findings), res.out


def test_the_rest_of_a_merge_that_github_made_is_scanned(tmp_path):
    s = R.Scratch(tmp_path)
    side = s.commit({**s.clean, b"f": b"c\n"}, [s.base])
    merge = s.commit({**s.clean, b"f": b"c\n" + T + b"\n"}, [s.base, side], committer=GITHUB, msg=b"Merge pull request #7 from x/" + T + b"-fix\n")
    res = R.run_tool("commits", s, s.base, merge)
    assert_red(res, at=merge)
    places = [w for _c, w, _r in res.findings]
    assert any(w.startswith("message") for w in places) and any("path #" in w for w in places), places


# ---- the guard's own lines are not printed, and its verdict is checked ---------------------------------------------------------

def test_the_guards_own_finding_lines_are_not_printed(tmp_path):
    s, _a, each, net = planted_both_red(tmp_path, {b"n.txt": LINE})
    for res in (each, net):
        assert "raw/" not in res.out and "views/" not in res.out, res.out


def test_the_scan_of_the_net_difference_reads_the_whole_new_file(tmp_path):
    """The whole new file is read, not only the lines the change adds: a term that the base already held in a file the change
    touches is a finding (today's files are clean, so this costs nothing and nothing is rebuilt from a patch)."""
    s = R.Scratch(tmp_path, base_files={b"README": b"c\n", b"n.txt": b"one\n" + LINE})
    a, _b = s.planted({b"n.txt": b"one\n" + LINE + b"three\n"})
    assert_red(R.run_tool("diff", s, s.base, a))


def test_a_file_that_the_change_does_not_touch_is_not_read(tmp_path):
    s = R.Scratch(tmp_path, base_files={b"README": b"c\n", b"old.txt": LINE})
    a, b = s.planted({b"n.txt": b"clean\n"})
    each, net = R.both_scans(s, a, b)
    assert each.rc == 0 and net.rc == 0, each.out + net.out
