"""The shared publication scan by itself: tools/publication_scan.py (the scanning) and tools/publication_read.py (the reading).

They are shared code: other projects copy the two files unchanged and call them with their own terms. So these tests call
the scan with no ComposeIO file at all (two made-up terms files, a scratch repository), and pin what makes the files shareable:
only git and the standard library, no project's name in them, exit 0 for a pass and one sentence for anything else.
"""
from __future__ import annotations

import ast
import base64
import gzip
import importlib.util
import io
import json
import os
import pathlib
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile

import pytest

HERE = pathlib.Path(__file__).resolve().parent


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


R = _load(HERE / "_leakcheck_repo.py", "_composeio_leakcheck_repo_for_scan")
TOOLS = R.REPO / "tools"
SCAN, READ_FILE = TOOLS / "publication_scan.py", TOOLS / "publication_read.py"
READ = _load(READ_FILE, "_publication_read_under_test")
T, TERM, PHRASE, UMLAUT = R.T, R.TERM, R.PHRASE, R.UMLAUT
LINE = b"x " + T + b"\n"


class Run:
    def __init__(self, proc, report):
        self.rc, self.out = proc.returncode, (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
        self.doc = json.loads(report.read_text(encoding="utf-8")) if report.exists() else {}

    @property
    def places(self):
        return [(c["commit"], f["where"], f["rule"]) for c in self.doc.get("commits", []) for f in c["findings"]] + [
            (None, f["where"], f["rule"]) for f in self.doc.get("findings", [])]


def scan(s, *args, terms=None, env=None):
    private = R.private_dir(s.tmp)
    report = s.tmp / "scan-report.json"
    if report.exists():
        report.unlink()
    files = terms if terms is not None else [private / "publish-vocabulary.tsv", private / "disclosure-denylist.tsv"]
    cmd = [sys.executable, "-I", str(SCAN), "--repo", str(s.path), "--report", str(report), *args]
    for f in files:
        cmd += ["--terms", str(f)]
    return Run(subprocess.run(cmd, capture_output=True, env=env or s.env, timeout=300), report)


def assert_refused(run, terms=(TERM,)):
    assert run.rc != 0, run.out
    assert run.doc.get("result") == "refused", run.out
    last = [ln for ln in run.out.splitlines() if ln.strip()][-1]
    assert last.startswith("REFUSED: ") and last.endswith("."), run.out
    assert run.out.count("REFUSED: ") == 1 and "PASS" not in run.out and "Traceback" not in run.out, run.out
    assert not any(t.lower() in (run.out + json.dumps(run.doc)).lower() for t in terms), run.out


# ---- the contract: exit 0 is a pass, anything else a refusal with one sentence ------------------------------------------------

def test_a_clean_range_passes_with_exit_0_and_says_what_it_read(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"n.txt": b"clean\n"})
    run = scan(s, "--base", s.base, "--head", b)
    assert run.rc == 0 and run.doc["result"] == "pass", run.out
    assert run.out.strip().startswith("PASS: 2 commit(s), 1 path(s)") and "REFUSED" not in run.out, run.out
    assert run.doc["read"]["commits"] == 2 and run.doc["kinds"] == {"text": 1}, run.doc


def test_a_planted_term_is_a_refusal_with_one_sentence_and_the_place(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"docs/n.txt": b"clean\n" + LINE})
    run = scan(s, "--base", s.base, "--head", b)
    assert_refused(run)
    assert (a, "path #1 docs/n.txt:2", "made-up-term") in run.places, run.places
    assert f"commit {a[:12]} (against parent {s.base[:12]}): path #1 docs/n.txt:2  [made-up-term]" in run.out, run.out


def test_the_net_difference_and_one_tree_can_be_scanned(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"n.txt": LINE})
    assert_refused(scan(s, "--base", s.base, "--head", a, "--net"))
    assert scan(s, "--base", s.base, "--head", b, "--net").rc == 0                 # the net difference of the whole range is clean
    tree = scan(s, "--tree", a)
    assert_refused(tree)
    assert tree.doc["read"]["paths"] == 2 and tree.doc["read"]["commits"] == 0, tree.doc    # the whole tree, no commit object
    assert scan(s, "--tree", b).rc == 0


def test_all_history_reads_the_first_commit_too(tmp_path):
    s = R.Scratch(tmp_path, base_files={b"README": LINE})
    tip = s.commit({b"README": b"clean\n"}, [s.base])
    assert scan(s, "--base", s.base, "--head", tip).rc == 0
    run = scan(s, "--head", tip, "--all-history")
    assert_refused(run)
    assert any(c == s.base for c, _w, _r in run.places), run.places


def test_the_arguments_must_name_a_range_or_a_tree(tmp_path):
    s = R.Scratch(tmp_path)
    for args in ([], ["--head", s.base], ["--base", s.base, "--head", s.base, "--tree", s.base], ["--head", s.base, "--net", "--all-history"]):
        assert scan(s, *args).rc == 2
    assert_refused(scan(s, "--base", "no-such-ref", "--head", s.base))
    assert_refused(scan(s, "--base", s.base, "--head", s.base))                     # a range with no commit


# ---- the terms files ----------------------------------------------------------------------------------------------------------------

GOOD = "(?i)zorblaxcorp\tZorblaxCorp\tmade up\tmade-up-term\n"
BAD_TERMS = {
    "empty": ("", "empty"),
    "comments only": ("# a comment\n\n", "empty"),
    "not UTF-8": (b"\xff\xfe\x00", "cannot be read"),
    "a bad pattern": (GOOD + "(secretpat\tsecretpat\twhy\n", "line 2: bad regular expression"),
    "a rule that misses its control": ("abc\txyz\twhy\n", "does not match its own control"),
    "a row with two fields": (GOOD + "onlypattern\tcontrol\n", "line 2: malformed row"),
}


@pytest.mark.parametrize("name", sorted(BAD_TERMS))
def test_a_terms_file_that_cannot_be_used_is_a_refusal_that_quotes_no_rule(tmp_path, name):
    content, must_say = BAD_TERMS[name]
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"n.txt": b"clean\n"})
    bad = tmp_path / "bad.tsv"
    bad.write_bytes(content if isinstance(content, bytes) else content.encode())
    good = tmp_path / "good.tsv"
    good.write_text("(?i)flimflamhost\tflimflamhost\tmade up\tmade-up-host\n")
    run = scan(s, "--base", s.base, "--head", b, terms=[good, bad])
    assert_refused(run, terms=("secretpat", "xyz", "onlypattern"))
    assert "terms file 2" in run.out and must_say in run.out, run.out


def test_a_missing_terms_file_no_terms_file_and_two_equal_ones_are_refusals(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"n.txt": b"clean\n"})
    good = tmp_path / "good.tsv"
    good.write_text(GOOD)
    same = tmp_path / "same.tsv"
    same.write_text(GOOD)
    locked = tmp_path / "locked.tsv"
    locked.write_text(GOOD + "# other\n")
    os.chmod(locked, 0)
    cases = [([good, tmp_path / "none.tsv"], "terms file 2: cannot be read"), ([], "no terms file"), ([good, same], "the same content")]
    if os.geteuid() != 0:                       # the administrator reads a file without permission, so that case proves nothing there
        cases.append(([good, locked], "terms file 2: cannot be read"))
    for files, must_say in cases:
        run = scan(s, "--base", s.base, "--head", b, terms=files)
        assert_refused(run)
        assert must_say in run.out, run.out


def test_a_rule_without_a_name_is_named_by_its_line_and_matches_without_regard_to_case(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"n.txt": b"x ZORBLAXCORP\n"})
    terms = tmp_path / "t.tsv"
    terms.write_text("# first line\nzorblaxcorp\tzorblaxcorp\tmade up\n")
    run = scan(s, "--base", s.base, "--head", b, terms=[terms])
    assert_refused(run)
    assert {r for _c, _w, r in run.places} == {"rule-2"}, run.places


# ---- the same findings as the guard that matched until now ----------------------------------------------------------------------

def test_the_scan_and_the_guard_give_the_same_findings_over_the_same_objects(tmp_path):
    """The scan matches the terms itself. tools/disclosure_guard.py, which matched them until now, is run over the very folder
    of numbered objects that the scan wrote: for the files and the table of paths, both must name the same lines and rules."""
    s = R.Scratch(tmp_path)
    files = {b"a.txt": b"clean\n" + LINE + b"clean\rname flimflamhost\x0cQuux Widgets " + T + b"\n",
             b"docs/" + T + b".md": b"clean\n", b"b.bmp": b"BM\0\xff " + T + b"\nflimflamhost\n" + b"\0" * 30,
             b"l": (b"120000", b"../" + T), b"c.txt": ("x " + UMLAUT + "\n").encode(), b"d.txt": b"caf\xe9 " + T + b"\n",
             b"e.txt": b"/" + b"Users/" + b"jdoe/checkout\n"}
    a, b = s.planted(files)
    work = tmp_path / "work"
    private = R.private_dir(tmp_path)
    run = scan(s, "--base", s.base, "--head", a, "--work", str(work))
    assert run.rc == 1, run.out
    env = {**s.env, "FACTLATTICE_PUBLISH_VOCAB": str(private / "publish-vocabulary.tsv"), "FACTLATTICE_DISCLOSURE_RULES": str(private / "disclosure-denylist.tsv")}
    report = tmp_path / "guard.json"
    subprocess.run([sys.executable, "-I", str(TOOLS / "disclosure_guard.py"), "--publication", str(work / "raw"), "--report", str(report)],
                   env=env, capture_output=True, timeout=120)
    guard = json.loads(report.read_text())
    assert guard["result"] == "red", guard
    labels = run.doc["objects"]
    theirs = set()
    for f in guard["findings"]:
        if f["rule"].startswith("absolute-"):
            continue                                             # the guard's own structural rules: the caller adds them as a terms file
        name = f["path"]
        if name == "paths":
            theirs.add((f"path #{f['line']}", 0, f["rule"]))
        elif labels[int(name[1:]) - 1].startswith("path #"):
            theirs.add((labels[int(name[1:]) - 1].split(" ")[1], f["line"], f["rule"]))
    ours = set()
    for _c, where, rule in run.places:
        if where.startswith("path #") and "(" not in where:          # a reading in brackets is one the guard does not make
            number, _space, rest = where[len("path "):].partition(" ")
            line = int(rest.rsplit(":", 1)[1])
            ours.add((f"path {number}" if line == 0 else number, line, rule))
    assert theirs and ours == theirs, (sorted(ours), sorted(theirs))
    assert len(ours) >= 9, sorted(ours)


# ---- a list of cases from another project's gate (each must be refused) --------------------------------------------------------

def _zip(body, method):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as z:
        z.writestr("a.txt", body)
    return buf.getvalue()


def _png(kind, body):
    import struct
    import zlib

    def chunk(k, b):
        return struct.pack(">I", len(b)) + k + b + struct.pack(">I", zlib.crc32(k + b))
    packed = b"Comment\0\0" + zlib.compress(body) if kind == b"zTXt" else b"Comment\0" + body
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", b"\0\0\0\1\0\0\0\1\x08\0\0\0\0") + chunk(kind, packed) + chunk(b"IEND", b"")


TWO = PHRASE.encode()
UM = UMLAUT.encode()
CASE_LIST = {
    "0 control, a plain file": ({b"n.txt": LINE}, {}),
    "0 control, a two-word term on one line": ({b"n.txt": b"by " + TWO + b"\n"}, {}),
    "0 control, a non-ASCII term in UTF-8": ({b"n.txt": b"by " + UM + b"\n"}, {}),
    "1a a name with a space": ({b"my notes.txt": LINE}, {}),
    "1b a non-ASCII letter in the name": ({"n\u00f6tes.txt".encode(): LINE}, {}),
    "2a a lone CR": ({b"n.txt": b"a\rname " + T + b"\n"}, {}),
    "2b U+2028": ({b"n.txt": "a\u2028name ".encode() + T + b"\n"}, {}),
    "3 two plus signs, the term on the line": ({b"n.txt": b"++ " + T + b"\n"}, {}),
    "3 two plus signs, the term on the next line": ({b"n.txt": b"++ x\n" + T + b"\n"}, {}),
    "3 two dashes, the term on the line": ({b"n.txt": b"-- " + T + b"\n"}, {}),
    "3 two dashes, the term on the next line": ({b"n.txt": b"-- x\n" + T + b"\n"}, {}),
    "3e two plus signs, appended to a file that exists": ({b"README": b"clean\n++ " + T + b"\n"}, {}),
    "3f two dashes, appended to a file that exists": ({b"README": b"clean\n-- x\n" + T + b"\n"}, {}),
    "4a UTF-16 with a mark": ({b"n.txt": ("x " + TERM + "\n").encode("utf-16")}, {}),
    "4b UTF-16 little endian, no mark": ({b"n.txt": ("a line\nx " + TERM + "\n").encode("utf-16-le")}, {}),
    "4b UTF-16 big endian, no mark": ({b"n.txt": ("a line\nx " + TERM + "\n").encode("utf-16-be")}, {}),
    "4c latin-1, an ASCII term": ({b"n.txt": b"caf\xe9 " + T + b"\n"}, {}),
    "4d latin-1, a term with a non-ASCII letter": ({b"n.txt": b"by " + UMLAUT.encode("latin-1") + b"\n"}, {}),
    "4e UTF-16 with a mark, a term with a non-ASCII letter": ({b"n.txt": ("by " + UMLAUT + "\n").encode("utf-16")}, {}),
    "5a a zip, deflated": ({b"a.zip": _zip(LINE * 9, zipfile.ZIP_DEFLATED)}, {}),
    "5a a zip, stored": ({b"a.zip": _zip(LINE, zipfile.ZIP_STORED)}, {}),
    "5b gzip": ({b"a.gz": gzip.compress(LINE * 9)}, {}),
    "5c a PNG's tEXt": ({b"a.png": _png(b"tEXt", T)}, {}),
    "5c2 a PNG's zTXt": ({b"a.png": _png(b"zTXt", T * 5)}, {}),
    "6a a two-word term wraps": ({b"n.txt": b"made by Quux\nWidgets for us\n"}, {}),
    "6b it wraps, with a comment mark on line 2": ({b"n.txt": b"# made by Quux\n# Widgets for us\n"}, {}),
    "7a a term only in a commit message": ({}, {"msg": b"about " + T + b"\n"}),
    "7b a term only in a file name": ({b"docs/" + T + b".txt": b"clean\n"}, {}),
    "7c the middle commit, the last removes it": ({b"n.txt": LINE}, {}),
}


@pytest.mark.parametrize("name", sorted(CASE_LIST))
def test_each_case_of_the_shared_list_is_refused(tmp_path, name):
    files, how = CASE_LIST[name]
    s = R.Scratch(tmp_path)
    a, b = s.planted(files, **how)
    run = scan(s, "--base", s.base, "--head", b)
    assert_refused(run, terms=(TERM, PHRASE, UMLAUT, "llerzorb"))
    assert any(c == a for c, _w, _r in run.places), run.places


def test_case_0_a_clean_file_passes_and_case_8_a_file_only_in_a_merge_is_refused(tmp_path):
    s = R.Scratch(tmp_path)
    left = s.commit({**s.clean, b"l.txt": b"clean\n"}, [s.base])
    right = s.commit({**s.clean, b"r.txt": b"clean\n"}, [s.base], when=b"1700000001")
    assert scan(s, "--base", s.base, "--head", left).rc == 0
    merge = s.commit({**s.clean, b"l.txt": b"clean\n", b"r.txt": b"clean\n", b"only-in-the-merge.txt": LINE}, [left, right])
    tip = s.commit(s.clean, [merge])
    run = scan(s, "--base", s.base, "--head", tip)
    assert_refused(run)
    assert {c for c, _w, _r in run.places} == {merge}, run.places


def test_case_9_an_object_that_is_broken_is_refused(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"n.txt": b"clean and long enough to be damaged\n" * 20})
    oid = s.blob(b"clean and long enough to be damaged\n" * 20).decode()
    path = s.path / ".git" / "objects" / oid[:2] / oid[2:]
    os.chmod(path, 0o644)
    path.write_bytes(path.read_bytes()[:20])
    assert_refused(scan(s, "--base", s.base, "--head", b))
    path.write_bytes(b"not an object")
    assert_refused(scan(s, "--base", s.base, "--head", b))


# ---- refusals that only plumbing can stage -----------------------------------------------------------------------------------------

def test_a_longer_range_than_the_limit_is_refused(tmp_path):
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"n.txt": b"clean\n"})
    c = s.commit({**s.clean, b"m.txt": b"clean\n"}, [b])
    assert scan(s, "--base", s.base, "--head", c, "--max-commits", "3").rc == 0
    run = scan(s, "--base", s.base, "--head", c, "--max-commits", "2")
    assert_refused(run)
    assert "3 commits, more than 2" in run.out, run.out
    assert _load(SCAN, "_publication_scan_limit").MAX_COMMITS == 200


WHO_LINE = b"x <y> 1 +0000\n"
BAD_COMMITS = {
    "no author": b"tree TREE\nparent BASE\ncommitter " + WHO_LINE + b"\nm\n",
    "an author line that is not one": b"tree TREE\nparent BASE\nauthor a b c\ncommitter " + WHO_LINE + b"\nm\n",
    "two authors": b"tree TREE\nparent BASE\nauthor " + WHO_LINE + b"author " + WHO_LINE + b"committer " + WHO_LINE + b"\nm\n",
    "a parent that is not there": b"tree TREE\nparent " + b"1" * 40 + b"\nauthor " + WHO_LINE + b"committer " + WHO_LINE + b"\nm\n",
    "a parent that is a file": b"tree TREE\nparent BLOB\nauthor " + WHO_LINE + b"committer " + WHO_LINE + b"\nm\n",
    "no header end": b"tree TREE",
}


@pytest.mark.parametrize("name", sorted(BAD_COMMITS))
def test_a_commit_that_cannot_be_read_as_one_is_refused(tmp_path, name):
    s = R.Scratch(tmp_path)
    tree = s.git("rev-parse", s.base + "^{tree}").encode()
    raw = BAD_COMMITS[name].replace(b"TREE", tree).replace(b"BASE", s.base.encode()).replace(b"BLOB", s.blob(b"clean\n"))
    head = s.git("hash-object", "-t", "commit", "-w", "--stdin", "--literally", data=raw)
    run = scan(s, "--base", s.base, "--head", head)
    assert run.rc != 0 and "PASS" not in run.out and "Traceback" not in run.out, run.out


def test_the_base64_of_a_signature_is_read_as_the_bytes_it_holds(tmp_path):
    """Random base64 would match a short rule by chance, and a term inside a signature's packets would not be seen. Only a whole
    signature is read so: base64 letters that are none are matched as they stand too (test_publication_nothing_lost.py)."""
    s = R.Scratch(tmp_path)

    def signed(body):
        return b"gpgsig -----BEGIN PGP SIGNATURE-----\n \n " + body + b"\n -----END PGP SIGNATURE-----\n"

    def packet(body):
        return base64.b64encode(b"\x88" + bytes([len(body) + 1]) + b"\x04" + body)
    letters = (TERM + "x").encode()                                   # 12 base64 letters that spell the term: not a finding
    assert len(letters) % 4 == 0 and letters in packet(base64.b64decode(letters) * 3)
    chance = s.commit(s.clean, [s.base], extra=signed(packet(base64.b64decode(letters) * 3)))
    assert scan(s, "--base", s.base, "--head", chance).rc == 0
    inside = s.commit(s.clean, [s.base], extra=signed(packet(b" issuer " + T + b" \x00\x02")))
    run = scan(s, "--base", s.base, "--head", inside)
    assert_refused(run)
    assert any(w.startswith("gpgsig") for _c, w, _r in run.places), run.places
    broken = s.commit(s.clean, [s.base], extra=signed(b"not base64 at all: " + T))
    assert_refused(scan(s, "--base", s.base, "--head", broken))


# ---- the signature of a signed commit: material is not text, the text fields of it are --------------------------------------------

def _subpacket(kind, content):
    size = len(content) + 1
    head = bytes([size]) if size < 192 else bytes([192 + ((size - 192) >> 8), (size - 192) & 255])
    return head + bytes([kind]) + content


def _openpgp_signature(hashed=b"", unhashed=b"", material=b"", version=4):
    """One OpenPGP signature packet (RSA, SHA-256) of the shape that GitHub and gpg write, around the given material."""
    wide = ">I" if version > 4 else ">H"
    body = bytes([version, 0, 1, 8]) + struct.pack(wide, len(hashed)) + hashed + struct.pack(wide, len(unhashed)) + unhashed
    body += b"\xab\xcd" + (b"\x10" + bytes(16) if version == 6 else b"") + struct.pack(">H", len(material) * 8) + material   # a version 6 packet holds a salt
    return b"\xc2" + (bytes([len(body)]) if len(body) < 192 else bytes([192 + ((len(body) - 192) >> 8), (len(body) - 192) & 255])) + body


def _armor_lines(raw, crc=True):
    text = base64.b64encode(raw).decode()
    lines = [text[i:i + 64] for i in range(0, len(text), 64)]
    if crc:
        value = 0xB704CE
        for byte in raw:
            value ^= byte << 16
            for _ in range(8):
                value = ((value << 1) ^ 0x1864CFB) if value & 0x800000 else value << 1
        lines.append("=" + base64.b64encode(value.to_bytes(4, "big")[1:]).decode())
    return ["-----BEGIN PGP SIGNATURE-----", ""] + lines + ["-----END PGP SIGNATURE-----"]


def _signed(lines):
    return b"gpgsig " + "\n ".join(lines).encode() + b"\n"


def _github_shaped(material=None, fingerprint=None, extra_hashed=b"", extra_unhashed=b""):
    """A signature with the subpackets of a real one: creation time and issuer fingerprint hashed, issuer key id not."""
    rng = random.Random(7)
    hashed = _subpacket(2, b"\x65\x4f\x00\x00") + _subpacket(33, b"\x04" + (fingerprint or rng.randbytes(20))) + extra_hashed
    unhashed = _subpacket(16, rng.randbytes(8)) + extra_unhashed
    return _openpgp_signature(hashed, unhashed, material or rng.randbytes(256))


@pytest.mark.parametrize("where", ["the signature value", "the issuer fingerprint", "both"])
def test_the_material_of_a_proven_signature_is_not_text(tmp_path, where):
    """A term that the random bytes of a whole, proven signature happen to spell is nobody's text: the key ids, fingerprints,
    times and the signature value are not matched, however they are read."""
    s = R.Scratch(tmp_path)
    rng = random.Random(8)
    material = rng.randbytes(100) + T + rng.randbytes(100) if where != "the issuer fingerprint" else None
    fingerprint = T + rng.randbytes(9) if where != "the signature value" else None
    raw = _github_shaped(material=material, fingerprint=fingerprint)
    assert raw.count(T) >= 1 and READ._proven("PGP SIGNATURE", _armor_lines(raw)[2:-1])
    head = s.commit(s.clean, [s.base], extra=_signed(_armor_lines(raw)))
    run = scan(s, "--base", s.base, "--head", head)
    assert run.rc == 0, (run.out, run.places)


TEXT_SUBPACKETS = {
    "the name of a notation": (20, b"\x80\0\0\0" + struct.pack(">HH", len(T), 1) + T + b"v"),
    "the value of a notation": (20, b"\x80\0\0\0" + struct.pack(">HH", 1, len(T)) + b"n" + T),
    "a notation that is not marked as text": (20, b"\0\0\0\0" + struct.pack(">HH", 1, len(T) + 2) + b"n" + b"\x01" + T + b"\x02"),
    "the signer's user id": (28, b"Jane " + T + b" <j@example.org>"),
    "a policy URI": (26, b"https://example.org/" + T),
    "a preferred key server": (24, b"hkps://" + T + b".example.org"),
    "a reason for revocation": (29, b"\x20" + T),
    "a regular expression": (6, b"<[^>]+[@.]" + T + b">$\0"),
    "a kind of subpacket that is not known": (100, b"made up " + T),
}


@pytest.mark.parametrize("name", sorted(TEXT_SUBPACKETS))
@pytest.mark.parametrize("area", ["hashed", "unhashed"])
def test_a_text_subpacket_of_a_proven_signature_is_matched(tmp_path, name, area):
    s = R.Scratch(tmp_path)
    kind, content = TEXT_SUBPACKETS[name]
    raw = _github_shaped(**{"extra_" + area: _subpacket(kind, content)})
    assert READ._proven("PGP SIGNATURE", _armor_lines(raw)[2:-1])
    head = s.commit(s.clean, [s.base], extra=_signed(_armor_lines(raw)))
    run = scan(s, "--base", s.base, "--head", head)
    assert_refused(run)
    assert any(w.startswith("gpgsig") for _c, w, _r in run.places), run.places


def test_a_signature_inside_a_signature_is_read_by_the_same_rule(tmp_path):
    s = R.Scratch(tmp_path)
    inner = _openpgp_signature(_subpacket(26, b"https://example.org/" + T), b"", b"\x01" * 40)
    raw = _github_shaped(extra_unhashed=_subpacket(32, inner[2:]))
    head = s.commit(s.clean, [s.base], extra=_signed(_armor_lines(raw)))
    assert_refused(scan(s, "--base", s.base, "--head", head))
    spelled = _openpgp_signature(b"", b"", b"\x01" * 20 + T)
    plain = _github_shaped(extra_unhashed=_subpacket(32, spelled[2:]))
    head = s.commit(s.clean, [s.base], extra=_signed(_armor_lines(plain)))
    assert scan(s, "--base", s.base, "--head", head).rc == 0


@pytest.mark.parametrize("version", [5, 6])
def test_the_newer_versions_of_a_signature_are_read_by_the_same_rule(tmp_path, version):
    s = R.Scratch(tmp_path)
    rng = random.Random(9)
    for hashed, material, found in ((_subpacket(2, bytes(4)), rng.randbytes(60) + T, False),
                                    (_subpacket(26, b"https://example.org/" + T), rng.randbytes(60), True)):
        raw = _openpgp_signature(hashed, b"", material, version=version)
        head = s.commit(s.clean, [s.base], extra=_signed(_armor_lines(raw)))
        run = scan(s, "--base", s.base, "--head", head)
        assert (run.rc != 0) == found, (version, run.out)


def test_a_signature_that_is_not_proven_is_still_matched_both_ways(tmp_path):
    """The same bytes as a proven signature that spells the term: with a wrong checksum or a short line the signature is not proven,
    and with a subpacket area that does not hold subpackets its bytes are read whole: a fake may carry anything."""
    s = R.Scratch(tmp_path)
    rng = random.Random(10)
    raw = _github_shaped(material=rng.randbytes(100) + T + rng.randbytes(100))
    lines = _armor_lines(raw)
    wrong_checksum = lines[:-2] + ["=AAAA", lines[-1]]
    short_line = lines[:2] + [lines[2][:40], lines[2][40:]] + lines[3:]
    broken_area = _openpgp_signature(b"\x7f\x02" + bytes(3), b"", rng.randbytes(100) + T)       # a subpacket longer than its area
    cases = {"a wrong checksum": wrong_checksum, "a short line": short_line, "an area that is none": _armor_lines(broken_area)}
    for name, case in cases.items():
        assert not READ._proven("PGP SIGNATURE", case[2:-1]) or name == "an area that is none", name
        head = s.commit(s.clean, [s.base], extra=_signed(case))
        run = scan(s, "--base", s.base, "--head", head)
        assert_refused(run)
        assert any(w.startswith("gpgsig") for _c, w, _r in run.places), (name, run.places)


@pytest.mark.parametrize("field,found", [(0, False), (1, True), (2, True), (3, True), (4, False)],
                         ids=["the key", "the namespace", "the reserved field", "the name of the hash", "the signature value"])
def test_only_the_text_fields_of_a_proven_ssh_signature_are_matched(tmp_path, field, found):
    s = R.Scratch(tmp_path)
    key, value = b"k" * 32, b"v" * 64
    spelled = {0: b"k" * 10 + T + b"k" * 11, 4: b"v" * 20 + T + b"v" * 33}
    fields = [b"\0\0\0\x0bssh-ed25519\0\0\0 " + key, b"git", b"", b"sha512", b"\0\0\0\x0bssh-ed25519\0\0\0@" + value]
    if field in spelled:
        fields[field] = fields[field][:-len(spelled[field])] + spelled[field]
    else:
        fields[field] = T
    raw = b"SSHSIG\0\0\0\x01" + b"".join(struct.pack(">I", len(f)) + f for f in fields)
    lines = ["-----BEGIN SSH SIGNATURE-----"] + [base64.b64encode(raw).decode()[i:i + 70] for i in range(0, len(base64.b64encode(raw)), 70)] + ["-----END SSH SIGNATURE-----"]
    assert READ._proven("SSH SIGNATURE", lines[1:-1])
    head = s.commit(s.clean, [s.base], extra=_signed(lines))
    assert (scan(s, "--base", s.base, "--head", head).rc != 0) == found


def test_held_paths_a_noted_path_and_the_allowed_committer_are_the_callers_to_name(tmp_path):
    s = R.Scratch(tmp_path, base_files={b"README": b"c\n", b"HELD": b"kept/   # why\n#PENDING later/  # not yet\nexact.txt\n"})
    a, b = s.planted({b"kept/a.txt": b"clean\n", b"later/b.txt": b"clean\n", b"exact.txt": b"clean\n", b"exact.txt.bak": b"clean\n", b"watched.py": b"clean\n"})
    plain = scan(s, "--base", s.base, "--head", b)
    assert plain.rc == 0 and plain.doc["noted_paths"] == {}, plain.out
    run = scan(s, "--base", s.base, "--head", b, "--held-paths-file", "HELD", "--held-paths-rule", "must-not-cross", "--note-path", "watched.py")
    assert_refused(run)
    held = [w for _c, w, r in run.places if r == "must-not-cross"]
    assert len(held) == 2 and all(set(w.split(" ")[2].split(":")[0]) <= {"*", "/"} for w in held), run.places
    assert "kept" not in run.out and "exact" not in json.dumps(run.doc["commits"]), run.out
    assert run.doc["noted_paths"] == {"watched.py": [a[:12]]}, run.doc["noted_paths"]
    side = s.commit({**s.clean, b"f": b"c\n"}, [s.base])
    merge = s.commit({**s.clean, b"f": b"c\n"}, [s.base, side], committer=(b"GitHub", R.GITHUB_ADDRESS.encode()))
    assert scan(s, "--base", s.base, "--head", merge).rc == 1
    assert scan(s, "--base", s.base, "--head", merge, "--allow-merge-committer", f"GitHub <{R.GITHUB_ADDRESS}>").rc == 0


class _Answers:
    """A git that gives the sizes of two objects, and then `batch` for their bytes."""

    def __init__(self, sizes, batch):
        self.sizes, self.batch = sizes, batch

    def read(self, _command, how, data):
        return self.sizes if how == "--batch-check" else self.batch


@pytest.mark.parametrize("second", ["right", "another object of the same size", "bytes moved from one object to the next"])
def test_each_object_is_the_one_asked_for_and_has_its_own_size(second):
    """The length of the whole answer is right in every case here, so only the check of each single object can refuse."""
    one, two, other = "1" * 40, "2" * 40, "3" * 40
    batch = {"right": f"{one} blob 3\nabc\n{two} blob 3\ndef\n",
             "another object of the same size": f"{one} blob 3\nabc\n{other} blob 3\ndef\n",
             "bytes moved from one object to the next": f"{one} blob 3\nabcd\n{two} blob 3\nef\n"}[second]
    git = _Answers(f"{one} blob 3\n{two} blob 3\n".encode(), batch.encode())
    if second == "right":
        assert [body for _oid, _kind, body in READ.objects(git, [one, two])] == [b"abc", b"def"]
        return
    with pytest.raises(READ.Refused, match="other bytes"):
        list(READ.objects(git, [one, two]))


# ---- what makes the two files shareable ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("path", [SCAN, READ_FILE], ids=["scan", "read"])
def test_the_shared_files_need_only_the_standard_library_and_name_no_project(path):
    source = path.read_text(encoding="utf-8")
    assert source.isascii()
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= set(sys.stdlib_module_names), sorted(imported - set(sys.stdlib_module_names))
    low = source.lower()
    for word in ("composeio", "leakcheck", "publish-exclude", "github", "disclosure_guard", "factlattice", "/users/", "/volumes/"):
        assert word not in low, word


def test_the_scan_loads_only_its_own_sibling(tmp_path):
    """Copied alone into an empty folder, the two files run: nothing else of this repository is needed."""
    for f in (SCAN, READ_FILE):
        (tmp_path / f.name).write_bytes(f.read_bytes())
    s = R.Scratch(tmp_path)
    a, b = s.planted({b"n.txt": LINE})
    private = R.private_dir(tmp_path)
    p = subprocess.run([sys.executable, "-I", str(tmp_path / SCAN.name), "--repo", str(s.path), "--base", s.base, "--head", b,
                        "--terms", str(private / "publish-vocabulary.tsv")], capture_output=True, text=True, env=s.env, cwd=tmp_path, timeout=120)
    assert p.returncode == 1 and p.stdout.strip().endswith("."), p.stdout + p.stderr
    assert "REFUSED: 1 finding(s)" in p.stdout, p.stdout


# ---- the reading, from bytes -----------------------------------------------------------------------------------------------------

def test_packed_content_over_the_limit_is_unreadable_and_within_it_is_read():
    data = gzip.compress(b"clean " * 4000)
    small = READ.Budget(limit=1000)
    with pytest.raises(READ.Unreadable, match="over the limit"):
        READ.members(data, "gzip", small)
    budget = READ.Budget()
    assert READ.members(data, "gzip", budget)[0][1] == b"clean " * 4000 and budget.left == READ.LIMIT - 24000
    assert READ.LIMIT == 200 * 1024 * 1024 and READ.MAX_DEPTH == 3


def test_every_character_that_ends_a_line_for_some_program_ends_one_here():
    text = "a\nb\rc\r\nd\x0be\x0cf\x1cg\x1dh\x1ei\x85j\u2028k\u2029l"
    assert READ.split_lines(text) == list("abcdefghijkl")


def test_two_lines_are_joined_with_and_without_the_marks_between_them():
    assert READ.joined(["made by Quux", "Widgets"]) == [(1, "made by Quux Widgets")]
    assert (1, "# made by Quux Widgets for us") in READ.joined(["# made by Quux", "#   Widgets for us"])
    assert (1, 'x = ("made by Quux Widgets")') in READ.joined(['x = ("made by Quux "', '     "Widgets")'])
    assert READ.joined(["one", "", "two"]) == []
    assert len(READ.joined(["a" * 5000, "b" * 5000])[0][1]) == 2 * READ.SIDE + 1


def test_other_forms_are_made_only_for_lines_that_differ():
    assert READ.other_forms(["plain", "also plain"]) == []
    assert (1, "zorb") in READ.other_forms(["zor\u200bb"]) and (1, "m\u00fcller") in READ.other_forms(["mu\u0308ller"])


def test_the_kind_of_content_is_named_or_refused():
    assert READ.kind_of(b"plain text\n") == "text" and READ.kind_of("x".encode("utf-16")) == "text"
    assert READ.kind_of(gzip.compress(b"x")) == "gzip" and READ.kind_of(_zip(b"x", zipfile.ZIP_STORED)) == "zip"
    assert READ.kind_of(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR") == "png" and READ.kind_of(b"\0\1\0\0" + b"\0" * 20) == "truetype or opentype font"
    for refused in (b"\0\1\2 no format", b"7z\xbc\xaf\x27\x1c\0", b"%PDF-1.4\n", b"wOF2\0\1\0\0"):
        with pytest.raises(READ.Unreadable):
            READ.kind_of(refused)


# ---- a proven signature: only what the structure proves is random, at its exact length, is left out ---------------------------------

def _terms_file(tmp_path, term):
    path = tmp_path / "one-term.tsv"
    path.write_text(f"(?i){term}\t{term}\tmade up\tmade-up-one\n", encoding="utf-8")
    return path


def _packet(body, tag=2):
    n = len(body)
    head = bytes([n]) if n < 192 else (bytes([192 + ((n - 192) >> 8), (n - 192) & 255]) if n < 8384 else b"\xff" + n.to_bytes(4, "big"))
    return bytes([0xC0 | tag]) + head + body


def _v4(hashed=b"", unhashed=b"", tail=None, algo=1):
    """A version 4 body: RSA (or `algo`), SHA-256, the given areas, then the hash prefix and `tail` (a good MPI when None)."""
    tail = b"\x01\x00" + b"\x55" * 32 if tail is None else tail
    return (bytes([4, 0, algo, 8]) + struct.pack(">H", len(hashed)) + hashed + struct.pack(">H", len(unhashed)) + unhashed
            + b"\xab\xcd" + tail)


def _mpi(data):
    return struct.pack(">H", len(data) * 8) + data


def _refused_by_scan(tmp_path, extra, terms=None):
    tmp_path.mkdir(exist_ok=True)
    s = R.Scratch(tmp_path)
    head = s.commit(s.clean, [s.base], extra=extra)
    run = scan(s, "--base", s.base, "--head", head, terms=terms)
    assert "Traceback" not in run.out, run.out
    return run.rc != 0


def _ssh_lines(fields):
    raw = b"SSHSIG\0\0\0\x01" + b"".join(struct.pack(">I", len(f)) + f for f in fields)
    text = base64.b64encode(raw).decode()
    return ["-----BEGIN SSH SIGNATURE-----"] + [text[i:i + 70] for i in range(0, len(text), 70)] + ["-----END SSH SIGNATURE-----"]


def _string(b):
    return struct.pack(">I", len(b)) + b


def _ed25519_blob(key):
    return _string(b"ssh-ed25519") + _string(key)


def _ed25519_signature_blob(value):
    return _string(b"ssh-ed25519") + _string(value)


def _real_signed_commit(s, extra_config, env):
    tree = s.git("rev-parse", s.base + "^{tree}")
    args = ["git", "-c", "core.hooksPath=/dev/null"] + [x for kv in extra_config for x in ("-c", kv)]
    p = subprocess.run(args + ["commit-tree", "-S", "-p", s.base, "-m", "clean message", tree], cwd=s.path, capture_output=True,
                       env=env, timeout=120)
    assert p.returncode == 0, p.stderr.decode(errors="replace")[-400:]
    return p.stdout.decode().strip()


def _need(tool):
    if not shutil.which(tool):
        pytest.skip(f"{tool} is not installed here: this test of a real signature did not run")


@pytest.mark.parametrize("conf,uid,found", [("include-key-block\n", f"Jane {TERM} <jane@example.org>", True),
                                            ("sig-notation n@example.org=" + TERM + "\n", "N One <n1@example.org>", True),
                                            ("", "Plain <plain@example.org>", False),
                                            ("include-key-block\n", "Plain <plain@example.org>", False)],
                         ids=["a key block holds the signer's user id", "a notation of gpg", "a plain signature", "a key block without the term"])
def test_a_real_gpg_signature_is_read_by_what_it_holds(tmp_path, conf, uid, found):
    """The signature gpg writes for `git commit-tree -S`, in a throwaway key folder that is removed when the test ends."""
    _need("gpg")
    s = R.Scratch(tmp_path)
    with tempfile.TemporaryDirectory(prefix="g", dir="/tmp") as home:      # a short path: gpg-agent's socket has a length limit
        os.chmod(home, 0o700)
        env = {**s.env, "GNUPGHOME": home, "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": R.NOREPLY, "GIT_COMMITTER_NAME": "a",
               "GIT_COMMITTER_EMAIL": R.NOREPLY}
        try:
            pathlib.Path(home, "gpg.conf").write_text(conf)
            base = ["gpg", "--batch", "--pinentry-mode", "loopback", "--passphrase", ""]
            subprocess.run(base + ["--quick-generate-key", uid, "rsa2048", "sign", "never"], env=env, capture_output=True, timeout=120, check=True)
            colons = subprocess.run(base + ["--with-colons", "--list-secret-keys"], env=env, capture_output=True, timeout=60, check=True).stdout
            fingerprint = [ln.split(b":")[9] for ln in colons.splitlines() if ln.startswith(b"fpr")][0].decode()
            head = _real_signed_commit(s, ["user.signingkey=" + fingerprint], env)
        finally:
            subprocess.run(["gpgconf", "--kill", "all"], env=env, capture_output=True, timeout=60)
    assert b"gpgsig " in subprocess.run(["git", "cat-file", "commit", head], cwd=s.path, capture_output=True, env=s.env).stdout
    run = scan(s, "--base", s.base, "--head", head)
    assert (run.rc != 0) == found, (run.out, run.places)


@pytest.mark.parametrize("where", ["the key id of the certificate", "a principal"])
def test_a_real_ssh_certificate_is_read_whole_and_a_plain_key_is_not(tmp_path, where):
    _need("ssh-keygen")
    s = R.Scratch(tmp_path)
    keys = tmp_path / "keys"
    keys.mkdir()

    def keygen(*a):
        subprocess.run(["ssh-keygen", "-q", *a], check=True, capture_output=True, timeout=60)
    keygen("-t", "ed25519", "-N", "", "-f", str(keys / "ca"), "-C", "ca")
    keygen("-t", "ed25519", "-N", "", "-f", str(keys / "user"), "-C", "user")
    ident, principal = (f"jane@{TERM}.example", "git") if where.startswith("the key") else ("laptop", f"jane-{TERM}")
    keygen("-s", str(keys / "ca"), "-I", ident, "-n", principal, "-V", "+52w", str(keys / "user.pub"))
    env = {**s.env, "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": R.NOREPLY, "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": R.NOREPLY}
    head = _real_signed_commit(s, ["gpg.format=ssh", "user.signingkey=" + str(keys / "user-cert.pub")], env)
    run = scan(s, "--base", s.base, "--head", head)
    assert_refused(run, terms=())
    assert any(w.startswith("gpgsig") for _c, w, _r in run.places), run.places
    plain = _real_signed_commit(s, ["gpg.format=ssh", "user.signingkey=" + str(keys / "user.pub")], env)
    assert scan(s, "--base", s.base, "--head", plain).rc == 0


@pytest.mark.parametrize("header", ["gpgsig", "gpgsig-sha256"])
@pytest.mark.parametrize("shape", ["free text as the packet", "free text as a second packet", "free text in a signature inside one",
                                   "an exact packet"])
def test_a_version_3_packet_is_read_whole_unless_it_parses_exactly(tmp_path, header, shape):
    text = b"\x03 release notes for " + T + b" and friends, internal only"
    good = _packet(b"\x03\x05\x00" + b"\x01\x02\x03\x04" + b"\x07" * 8 + b"\x01\x08\xab\xcd" + _mpi(b"\x55" * 21 + T))
    assert READ._proven("PGP SIGNATURE", _armor_lines(good)[2:-1])
    raw = {"free text as the packet": _packet(text), "free text as a second packet": _packet(_v4()) + _packet(text),
           "free text in a signature inside one": _packet(_v4(unhashed=_subpacket(32, text))), "an exact packet": good}[shape]
    extra = header.encode() + _signed(_armor_lines(raw))[6:]
    assert _refused_by_scan(tmp_path, extra) == (shape != "an exact packet")


@pytest.mark.parametrize("name,tail", [
    ("text after the signature value", lambda: b"\x01\x00" + b"\x55" * 32 + b" signed by " + T + b" "),
    ("text and no signature value", lambda: b" the " + T + b" host"),
    ("a value that is shorter than it says", lambda: b"\x01\x00" + T),
    ("an algorithm that is not known", None),
])
def test_bytes_that_are_not_the_signature_value_are_read(tmp_path, name, tail):
    algo = 99 if tail is None else 1
    body = _v4(tail=b"\x01\x00" + b"\x55" * 10 + T if tail is None else tail(), algo=algo)
    assert _refused_by_scan(tmp_path, _signed(_armor_lines(_packet(body))))


def test_the_signature_value_at_its_exact_length_is_not_read_for_each_kind_of_key(tmp_path):
    rng = random.Random(11)
    parts = {"rsa": (1, [rng.randbytes(100) + T + rng.randbytes(100)]),
             "dsa": (17, [rng.randbytes(20), rng.randbytes(10) + T + rng.randbytes(7)]),
             "ecdsa": (19, [rng.randbytes(32), rng.randbytes(15) + T + rng.randbytes(6)]),
             "ed25519": (27, [rng.randbytes(20) + T + rng.randbytes(33)])}
    for name, (algo, pieces) in parts.items():
        tail = pieces[0] if algo == 27 else b"".join(_mpi(p) for p in pieces)
        raw = _packet(_v4(tail=tail, algo=algo))
        assert T in raw and READ._proven("PGP SIGNATURE", _armor_lines(raw)[2:-1])
        assert not _refused_by_scan(tmp_path / name, _signed(_armor_lines(raw))), name


@pytest.mark.parametrize("kind", [2, 3, 4, 9, 12, 16, 23, 25, 27, 30, 31, 33, 35, 37, 38, 11, 21, 22, 34, 39, 5, 7])
def test_a_subpacket_of_a_kind_that_is_random_is_read_when_its_length_is_not_its_own(tmp_path, kind):
    content = b"\0Jane " + T + b" <j@example.org>"
    assert _refused_by_scan(tmp_path, _signed(_armor_lines(_packet(_v4(hashed=_subpacket(kind, content))))))
    assert _refused_by_scan(tmp_path / "u", _signed(_armor_lines(_packet(_v4(unhashed=_subpacket(kind, content))))))


def test_a_key_block_is_read_whole(tmp_path):
    block = b"\x99\x00\x10\x04" + b"k" * 20 + b"\xb4\x15Jane " + T + b" <jane@example.org>"
    assert _refused_by_scan(tmp_path, _signed(_armor_lines(_packet(_v4(hashed=_subpacket(38, block))))))


@pytest.mark.parametrize("kind", [11, 21, 22, 34])
def test_a_list_of_algorithms_that_is_letters_is_read(tmp_path, kind):
    """The private algorithm numbers (100 to 110) are the letters d to n: a list of them can spell a word, so it is not skipped."""
    path = _terms_file(tmp_path, "hidden")
    assert _refused_by_scan(tmp_path / "x", _signed(_armor_lines(_packet(_v4(hashed=_subpacket(kind, b"hidden"))))), terms=[path])


def test_a_subpacket_at_its_exact_length_is_still_not_text(tmp_path):
    """The old case stays: a term that only random material spells (a key id, a time, a fingerprint, the hash prefix, a salt)."""
    rng = random.Random(12)
    fingerprint = b"\x04" + rng.randbytes(9) + T
    assert len(fingerprint) == 21
    hashed = (_subpacket(2, b"\x65\x4f\x00\x00") + _subpacket(33, fingerprint) + _subpacket(35, b"\x06" + rng.randbytes(32))
              + _subpacket(27, b"\x03") + _subpacket(11, bytes([9, 8, 7])) + _subpacket(21, bytes([8, 9, 10])) + _subpacket(22, bytes([2, 1]))
              + _subpacket(39, bytes([9, 2, 9, 3])) + _subpacket(30, b"\x01"))
    unhashed = _subpacket(16, b"\x01\x02" + T[:6])
    raw = _packet(_v4(hashed, unhashed))
    assert T in raw and READ._proven("PGP SIGNATURE", _armor_lines(raw)[2:-1])
    assert not _refused_by_scan(tmp_path, _signed(_armor_lines(raw)))
    salt = rng.randbytes(5) + T
    assert len(salt) == 16
    exact = _packet(bytes([6, 0, 1, 8]) + struct.pack(">I", 0) + struct.pack(">I", 0) + b"\xab\xcd" + bytes([16]) + salt + b"\x08\x00" + b"\x55" * 256)
    assert T in exact and not _refused_by_scan(tmp_path / "7", _signed(_armor_lines(exact)))


def test_a_term_split_over_a_notations_name_and_value_is_found(tmp_path):
    name_and_value = b"\x80\0\0\0" + struct.pack(">HH", 5, len(T) - 5) + T
    assert _refused_by_scan(tmp_path, _signed(_armor_lines(_packet(_v4(hashed=_subpacket(20, name_and_value))))))


def test_a_wide_term_without_a_zero_byte_in_a_user_id_is_found(tmp_path):
    wide = "\u0430\u043b\u044c\u0444\u0430\u043c\u043e\u0440"
    path = _terms_file(tmp_path, wide)
    raw = _packet(_v4(hashed=_subpacket(2, bytes(4)) + _subpacket(28, wide.encode("utf-16-le"))))
    assert _refused_by_scan(tmp_path / "w", _signed(_armor_lines(raw)), terms=[path])
    assert not _refused_by_scan(tmp_path / "n", _signed(_armor_lines(_packet(_v4()))), terms=[path])


SSH_KEY, SSH_VALUE = b"\x11" * 12 + T + b"\x22" * 9, b"\x33" * 20 + T + b"\x44" * 33
SSH_PLAIN = [_ed25519_blob(SSH_KEY), b"git", b"", b"sha512", _ed25519_signature_blob(SSH_VALUE)]
SSH_FREE = [b"owned by " + T + b" ops team, " * 2, b"signed at " + T + b" " * 40]
SSH_CERTIFICATE = (_string(b"ssh-ed25519-cert-v01" + b"@".join((b"", b"openssh.com"))) + _string(b"nonce") + _string(SSH_KEY) + struct.pack(">QI", 1, 1)
                   + _string(b"jane@" + T))
SSH_READ = {"a certificate": [SSH_CERTIFICATE] + SSH_PLAIN[1:], "free text as the key": [SSH_FREE[0]] + SSH_PLAIN[1:],
            "a key with bytes after it": [_ed25519_blob(SSH_KEY) + b" " + T] + SSH_PLAIN[1:],
            "an ed25519 key that is not 32 bytes": [_ed25519_blob(b"\x11" * 29 + T)] + SSH_PLAIN[1:],
            "free text as the signature": SSH_PLAIN[:4] + [SSH_FREE[1]],
            "a signature with bytes after it": SSH_PLAIN[:4] + [_ed25519_signature_blob(SSH_VALUE) + T],
            "a signature value that is not 64 bytes": SSH_PLAIN[:4] + [_ed25519_signature_blob(b"\x33" * 5 + T)],
            "a key type that is not known": [_string(b"ssh-made-up") + _string(T)] + SSH_PLAIN[1:]}


def test_an_ssh_signature_of_a_plain_key_leaves_out_the_numbers_of_the_key_and_of_the_value(tmp_path):
    assert T in SSH_KEY + SSH_VALUE and READ._proven("SSH SIGNATURE", _ssh_lines(SSH_PLAIN)[1:-1])
    assert not _refused_by_scan(tmp_path, _signed(_ssh_lines(SSH_PLAIN)))


@pytest.mark.parametrize("name", sorted(SSH_READ))
def test_an_ssh_signature_is_read_whole_where_its_key_or_value_does_not_parse_exactly(tmp_path, name):
    assert READ._proven("SSH SIGNATURE", _ssh_lines(SSH_READ[name])[1:-1]), name        # a signature that is proven: the rule under test
    assert _refused_by_scan(tmp_path, _signed(_ssh_lines(SSH_READ[name])))


_SK = b"@".join((b"", b"openssh.com"))
_NOISE = b"\x5a" * 20 + T + b"\x5a" * 20
SSH_KEY_TYPES = {
    "ssh-rsa": _string(b"ssh-rsa") + _string(b"\x01\x00\x01") + _string(b"\x00" + _NOISE),
    "ssh-dss": _string(b"ssh-dss") + b"".join(_string(_NOISE) for _ in range(4)),
    "ecdsa-sha2-nistp256": _string(b"ecdsa-sha2-nistp256") + _string(b"nistp256") + _string(b"\x04" + _NOISE + b"\x5a" * 13),
    "sk-ssh-ed25519": _string(b"sk-ssh-ed25519" + _SK) + _string(b"\x5a" * 10 + T + b"\x5a" * 11) + _string(b"ssh:"),
    "sk-ecdsa-sha2-nistp256": (_string(b"sk-ecdsa-sha2-nistp256" + _SK) + _string(b"nistp256") + _string(b"\x04" + _NOISE + b"\x5a" * 13)
                               + _string(b"ssh:")),
}
SSH_VALUE_TYPES = {"rsa-sha2-512": _string(b"rsa-sha2-512") + _string(_NOISE), "ssh-rsa": _string(b"ssh-rsa") + _string(_NOISE),
                   "ecdsa-sha2-nistp256": _string(b"ecdsa-sha2-nistp256") + _string(_string(b"\x5a" * 11 + T + b"\x5a" * 11) + _string(b"\x5a" * 32))}


@pytest.mark.parametrize("name", sorted(SSH_KEY_TYPES))
def test_the_numbers_of_each_kind_of_plain_ssh_key_are_left_out(tmp_path, name):
    fields = [SSH_KEY_TYPES[name], b"git", b"", b"sha512", SSH_VALUE_TYPES["rsa-sha2-512"]]
    assert T in SSH_KEY_TYPES[name] and READ._proven("SSH SIGNATURE", _ssh_lines(fields)[1:-1])
    assert not _refused_by_scan(tmp_path, _signed(_ssh_lines(fields)))


@pytest.mark.parametrize("name", sorted(SSH_VALUE_TYPES))
def test_the_value_of_each_kind_of_ssh_signature_is_left_out(tmp_path, name):
    fields = [SSH_KEY_TYPES["ssh-rsa"][:-len(_string(b"\x00" + _NOISE))] + _string(b"\x01\x02" * 20), b"git", b"", b"sha512", SSH_VALUE_TYPES[name]]
    assert READ._proven("SSH SIGNATURE", _ssh_lines(fields)[1:-1])
    assert not _refused_by_scan(tmp_path, _signed(_ssh_lines(fields)))


def test_an_ecdsa_point_of_the_wrong_length_is_read(tmp_path):
    key = _string(b"ecdsa-sha2-nistp256") + _string(b"nistp256") + _string(b"\x04" + _NOISE)
    fields = [key, b"git", b"", b"sha512", SSH_VALUE_TYPES["rsa-sha2-512"]]
    assert READ._proven("SSH SIGNATURE", _ssh_lines(fields)[1:-1])
    assert _refused_by_scan(tmp_path, _signed(_ssh_lines(fields)))


# ---- values that the structure does not prove random at their length are read (kind 37, legacy EdDSA, SSH ECDSA) -----------------

@pytest.mark.parametrize("size", [32, 64, 128])
@pytest.mark.parametrize("kind", ["a hashed subpacket", "an unhashed subpacket"])
def test_an_attested_certifications_subpacket_is_read_at_any_length(tmp_path, size, kind):
    """Kind 37 is rare; it is read as text, at its digest size too (32 bytes for SHA-256), so a term laid across its slots is found."""
    content = (b"\x5a" * 10 + T + b"\x5a" * 120)[:size]
    assert len(content) == size
    assert T in content
    sub = _subpacket(37, content)
    body = _v4(hashed=sub) if kind.startswith("a hashed") else _v4(unhashed=sub)
    assert _refused_by_scan(tmp_path, _signed(_armor_lines(_packet(body))))


def _eddsa(r, s_, version=4):
    if version == 3:
        return _packet(b"\x03\x05\x00" + b"\x01\x02\x03\x04" + b"\x07" * 8 + b"\x16\x08\xab\xcd" + _mpi(r) + _mpi(s_))
    return _packet(_v4(tail=_mpi(r) + _mpi(s_), algo=22))


@pytest.mark.parametrize("name,r,s_,version", [
    ("a long text as r", b"Release plan: " + T + b" ships to the internal fleet first. " * 4, b"\x6b" * 32, 4),
    ("a term as a 40-byte r", b"\x5a" * 10 + T + b"\x5a" * 19, b"\x6b" * 32, 4),
    ("a term in a 33-byte s", b"\x5a" * 32, b"\x5a" * 11 + T + b"\x5a" * 11, 4),
    ("a long text in a version 3 packet", b"Release plan: " + T + b" ships to the internal fleet first. " * 4, b"\x6b" * 32, 3),
])
def test_a_legacy_eddsa_value_longer_than_its_curve_is_read(tmp_path, name, r, s_, version):
    raw = _eddsa(r, s_, version)
    assert T in raw and READ._proven("PGP SIGNATURE", _armor_lines(raw)[2:-1])
    assert _refused_by_scan(tmp_path, _signed(_armor_lines(raw))), name


@pytest.mark.parametrize("bits", [253, 254, 255, 256])
@pytest.mark.parametrize("version", [3, 4])
def test_a_legacy_eddsa_value_of_the_size_of_its_curve_is_left_out(tmp_path, bits, version):
    """Real gpg writes two MPIs of 253 to 256 bits for an ed25519 key."""
    mpi = lambda data: struct.pack(">H", bits) + data
    r, s_ = b"\x5a" * 10 + T + b"\x5a" * 11, b"\x6b" * 32
    packet = (_packet(b"\x03\x05\x00" + b"\x01\x02\x03\x04" + b"\x07" * 8 + b"\x16\x08\xab\xcd" + mpi(r) + mpi(s_)) if version == 3
              else _packet(_v4(tail=mpi(r) + mpi(s_), algo=22)))
    assert T in packet and READ._proven("PGP SIGNATURE", _armor_lines(packet)[2:-1])
    assert not _refused_by_scan(tmp_path, _signed(_armor_lines(packet)))


def _ssh_with_value(value):
    return [_ed25519_blob(b"\x11" * 32), b"git", b"", b"sha512", value]


def _ecdsa_value(curve, r, s_, name=None):
    return _string(name or b"ecdsa-sha2-" + curve) + _string(_string(r) + _string(s_))


@pytest.mark.parametrize("name,value", [
    ("a long r on nistp256", _ecdsa_value(b"nistp256", b"Release plan: " + T + b" ships first. " * 8, b"\x5a" * 32)),
    ("r of 34 bytes on nistp256", _ecdsa_value(b"nistp256", b"\x5a" * 11 + T + b"\x5a" * 12, b"\x5a" * 32)),
    ("r of 50 bytes on nistp384", _ecdsa_value(b"nistp384", b"\x5a" * 20 + T + b"\x5a" * 19, b"\x5a" * 48)),
    ("s of 68 bytes on nistp521", _ecdsa_value(b"nistp521", b"\x5a" * 66, b"\x5a" * 28 + T + b"\x5a" * 29)),
    ("a curve that is not known", _ecdsa_value(b"x", b"\x5a" * 8 + T + b"\x5a" * 8, b"\x5a" * 32)),
    ("a name that does not name a curve", _ecdsa_value(b"nistp256", b"\x5a" * 8 + T + b"\x5a" * 8, b"\x5a" * 32, name=b"ecdsa-sha2-nistp257")),
    ("an ecdsa name for ed25519 keys", _ecdsa_value(b"x", b"\x5a" * 32, b"Signed by " + T + b" ops")),
])
def test_an_ssh_ecdsa_value_that_is_not_of_a_known_curve_and_its_size_is_read(tmp_path, name, value):
    fields = _ssh_with_value(value)
    assert T in value and READ._proven("SSH SIGNATURE", _ssh_lines(fields)[1:-1])
    assert _refused_by_scan(tmp_path, _signed(_ssh_lines(fields))), name


@pytest.mark.parametrize("curve,rs", [(b"nistp256", (33, 33)), (b"nistp256", (32, 32)), (b"nistp384", (49, 48)), (b"nistp521", (67, 66))])
def test_an_ssh_ecdsa_value_of_a_known_curve_and_its_size_is_left_out(tmp_path, curve, rs):
    r = b"\x5a" * 10 + T + b"\x5a" * (rs[0] - 10 - len(T))
    value = _ecdsa_value(curve, r, b"\x6b" * rs[1])
    fields = _ssh_with_value(value)
    assert T in value and READ._proven("SSH SIGNATURE", _ssh_lines(fields)[1:-1])
    assert not _refused_by_scan(tmp_path, _signed(_ssh_lines(fields)))


def _armor_of_commit(s, head):
    raw = subprocess.run(["git", "cat-file", "commit", head], cwd=s.path, capture_output=True, env=s.env, check=True).stdout
    headers, _message = READ.split_object(raw)
    lines = next(v for n, v in headers if n == b"gpgsig").decode().split("\n")
    start = next((k + 1 for k in range(1, len(lines)) if not lines[k].strip()), 1) if "PGP" in lines[0] else 1
    return raw, lines, start


def _a_term_found_only_in_the_value(raw, blob, value):
    """-> a short literal that the signature value holds, and that no other byte of the signature and no byte of the rest of the
    commit object holds: the term of a leak that only the value could carry. None when there is none. `blob` is the decoded
    signature, `value` the part of it that is the signature value (found by the caller from the format, not by the scan's own rule)."""
    outside = (blob.replace(value, b"") + raw.replace(blob, b"")).decode("latin-1").lower()
    best = None
    for run in re.findall(r"[A-Za-z0-9]{3,}", value.decode("latin-1")):
        for width in (4, 3):
            for i in range(len(run) - width + 1):
                cand = run[i:i + width].lower()
                if cand not in outside and (best is None or len(cand) > len(best)):
                    best = cand
    return best


def _gpg_value(blob):
    """-> the signature value of a version 4 OpenPGP signature packet (after both subpacket areas and the hash prefix)."""
    _tag, start, end = READ._pgp_packet(blob, 0)
    body = blob[start:end]
    pos = 4 + 2 + int.from_bytes(body[4:6], "big")
    pos += 2 + int.from_bytes(body[pos:pos + 2], "big")
    return body[pos + 2:]


def _ssh_value(blob):
    """-> the two numbers of the signature of an SSH signature (the last field: an algorithm name, then the value)."""
    fields, pos = [], 10
    for _n in range(5):
        size = int.from_bytes(blob[pos:pos + 4], "big")
        fields.append(blob[pos + 4:pos + 4 + size])
        pos += 4 + size
    return READ._strings(fields[4])[1]


def _real_value_is_not_read(tmp_path, make_commit, value_of, attempts=12):
    """Sign a commit for real until its signature value holds a literal that nothing else holds; scan it with that literal as the term."""
    for n in range(attempts):
        (tmp_path / f"t{n}").mkdir()
        s = R.Scratch(tmp_path / f"t{n}")
        head, env = make_commit(s)
        raw, lines, start = _armor_of_commit(s, head)
        blob = READ._decoded(lines[start:-1])
        term = _a_term_found_only_in_the_value(raw, blob, value_of(blob))
        if term:
            path = _terms_file(tmp_path / f"t{n}", term)
            run = scan(s, "--base", s.base, "--head", head, terms=[path])
            assert "Traceback" not in run.out, run.out
            return run.rc == 0, term
    pytest.fail("no real signature held a literal that only its value holds")


def _gpg_ed25519_commit(s):
    with tempfile.TemporaryDirectory(prefix="g", dir="/tmp") as home:      # a short path: gpg-agent's socket has a length limit
        os.chmod(home, 0o700)
        env = {**s.env, "GNUPGHOME": home, "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": R.NOREPLY, "GIT_COMMITTER_NAME": "a",
               "GIT_COMMITTER_EMAIL": R.NOREPLY}
        try:
            base = ["gpg", "--batch", "--pinentry-mode", "loopback", "--passphrase", ""]
            subprocess.run(base + ["--quick-generate-key", "Plain <plain@example.org>", "ed25519", "sign", "never"], env=env,
                           capture_output=True, timeout=120, check=True)
            colons = subprocess.run(base + ["--with-colons", "--list-secret-keys"], env=env, capture_output=True, timeout=60, check=True).stdout
            fingerprint = [ln.split(b":")[9] for ln in colons.splitlines() if ln.startswith(b"fpr")][0].decode()
            return _real_signed_commit(s, ["user.signingkey=" + fingerprint], env), env
        finally:
            subprocess.run(["gpgconf", "--kill", "all"], env=env, capture_output=True, timeout=60)


def test_a_real_gpg_ed25519_signature_value_is_left_out(tmp_path):
    _need("gpg")
    ok, term = _real_value_is_not_read(tmp_path, _gpg_ed25519_commit, _gpg_value)
    assert ok, f"a literal found only in the value ({term!r}) was refused"


@pytest.mark.parametrize("bits", ["256", "521"])
def test_a_real_ssh_ecdsa_signature_value_is_left_out(tmp_path, bits):
    _need("ssh-keygen")
    keys = tmp_path / "keys"
    keys.mkdir()
    subprocess.run(["ssh-keygen", "-q", "-t", "ecdsa", "-b", bits, "-N", "", "-f", str(keys / "k"), "-C", "k"], check=True, capture_output=True, timeout=60)

    def make(s):
        env = {**s.env, "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": R.NOREPLY, "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": R.NOREPLY}
        return _real_signed_commit(s, ["gpg.format=ssh", "user.signingkey=" + str(keys / "k.pub")], env), env
    ok, term = _real_value_is_not_read(tmp_path, make, _ssh_value)
    assert ok, f"a literal found only in the value ({term!r}) was refused"
