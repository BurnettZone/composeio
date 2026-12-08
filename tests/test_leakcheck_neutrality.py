"""The neutrality rules in ComposeIO's leak check: off by decision, honest when asked for.

[CXC-SCL-NEUTRALITY-OFF-UNLESS-ASKED] and [CXC-SCL-NEUTRALITY-OPT-IN-STAYS-HONEST] (corpora/platform-specs/96-composeio-spec-checklist.lts).

What these pin, each against a throwaway git repository and SYNTHETIC ids (no real agent or corpus id appears here):

  DEFAULT OFF, NEVER BY ACCIDENT. `leakcheck.py` loads no neutrality terms unless `--neutrality-terms` names a file. An ambient
  FACTLATTICE_NEUTRALITY_TERMS never loads them (docs/leakcheck/PUBLISHING.md records the owner's decision that agent role names
  are allowed in text). Pinned both ways, so neither removing the strip nor widening it goes unnoticed.

  WHEN ASKED, THE RULES FIRE (the negative controls). A synthetic private corpus id and a synthetic agent id, in a line of added
  text, in an added path, and in a commit message, each make the run RED. A gate fix that only made things pass would fail here.

  WHEN ASKED, THE TWO FALSE-POSITIVE CLASSES ARE GONE, AND NOTHING ELSE WITH THEM.
    - a corpus id whose directory `corpora/<id>/` already ships at the merge base is exempt (its path and a mention of it in text);
      a corpus id with no such directory (a private one, or a new directory the PR adds) still fires.
    - a SHORT agent id (three characters or fewer) is not matched inside the compressed or binary payload of a binary file; it still
      fires in a text file, in a PNG's text chunk, and a LONG id still fires anywhere in a binary file.
"""
from __future__ import annotations

import datetime
import importlib.util
import json
import os
import pathlib
import struct
import subprocess
import sys
import zlib

import pytest

NOREPLY = "@".join(("t", "users.noreply." + "github.com"))      # in parts: no file holds an address that a rule would find

REPO = pathlib.Path(__file__).resolve().parents[1]
LEAKCHECK = REPO / "tools" / "leakcheck.py"
GUARD = REPO / "tools" / "disclosure_guard.py"

AGENT_LONG = "zz-synthetic-agent"
AGENT_SHORT = "qx"                      # three characters or fewer: matched in UPPER case only (the guard's short-id rule)
CORPUS_PRIVATE = "example-private-corpus"
CORPUS_SHIPPED = "example-shipped-corpus"

SYNTH_VOCAB = "# synthetic\n\\bexample-private-host\\.invalid\\b\texample-private-host.invalid\tsynthetic\tsynthetic-host\n"
SYNTH_DENY = "# synthetic\n(?i)\\bexample corp\\b\tExample Corp\tsynthetic\tsynthetic-org\n"


def _engine_importable() -> bool:
    """True when the engine imports the way tools/disclosure_guard.py imports it: in a fresh `python -I` process with this checkout put
    first on sys.path. Probing this process instead is wrong: other test modules add an engine folder to sys.path at import time and
    never remove it, so the probe said yes while the leakcheck subprocess (which does not inherit sys.path) could not import it."""
    probe = ("import sys; sys.path.insert(0, sys.argv[1])\n"
             "from factlattice import registry\n"
             "from factlattice_engine import config\n"
             "from factlattice_engine.privacy import private_reason\n")
    try:
        return subprocess.run([sys.executable, "-I", "-c", probe, str(REPO)], capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


needs_engine = pytest.mark.skipif(not _engine_importable(), reason="the corpus exemption reads the FactLattice engine's registry loader")


def _guard():
    spec = importlib.util.spec_from_file_location("_guard_under_test", GUARD)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def write_terms(path: pathlib.Path, age_seconds: int = 60) -> pathlib.Path:
    g = _guard()
    agents = sorted([AGENT_LONG, AGENT_SHORT])
    corpora = sorted([CORPUS_PRIVATE, CORPUS_SHIPPED])
    stamp = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=age_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    doc = {"_header": {"generated_at": stamp, "generator": "synthetic", "sha256": g._neutrality_digest(agents, corpora, []),
                       "sources": {"hand_additions": {"synthetic": True}}},
           "agent_ids": agents, "corpus_ids": corpora, "word_ids": []}
    path.write_text(json.dumps(doc, indent=1, sort_keys=True), encoding="utf-8")
    return path


def git(repo, *args, data=None):
    p = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=" + NOREPLY, *args], capture_output=True, input=data)
    assert p.returncode == 0, p.stderr.decode(errors="replace")
    return p.stdout.decode(errors="replace").strip()


def commit(repo, files: dict, message="change"):
    for rel, content in files.items():
        f = repo / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
        git(repo, "add", rel)
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture()
def world(tmp_path):
    """-> (repo, base sha, private dir, terms file). The base ships corpora/<CORPUS_SHIPPED>/a.lts and one clean text file."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    base = commit(repo, {f"corpora/{CORPUS_SHIPPED}/a.lts": "# synthetic public corpus file\n", "README.md": "clean\n"}, "base")
    pdir = tmp_path / "private"
    pdir.mkdir()
    (pdir / "publish-vocabulary.tsv").write_text(SYNTH_VOCAB, encoding="utf-8")
    (pdir / "disclosure-denylist.tsv").write_text(SYNTH_DENY, encoding="utf-8")
    return repo, base, pdir, write_terms(tmp_path / "terms.json")


def run_leakcheck(repo, base, pdir, *extra, env_extra=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("FACTLATTICE_")}
    env.update(env_extra or {})
    p = subprocess.run([sys.executable, "-I", str(LEAKCHECK), "diff", "--base", base, "--head", "HEAD", "--repo", str(repo),
                        "--private-dir", str(pdir), *extra], capture_output=True, text=True, env=env)
    return p.returncode, p.stdout + p.stderr


def png(chunks: dict, idat: bytes) -> bytes:
    """A syntactically valid PNG: signature, IHDR, the given text chunks, one IDAT holding `idat` verbatim, IEND."""
    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
    out = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
    for kind, body in chunks.items():
        out += chunk(kind.encode("ascii"), body)
    return out + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


# bytes that are NOT valid UTF-8 and hold NULs, with a short id standing alone between non-alphanumerics: the shape of the
# false positive found in a compressed PNG (python/tests/render/reference_images/svg_anim_synthetic_t0_0.png)
COINCIDENCE = b"\x00\x01\xff\xfe\x00 QX \x00\xfe\xff\x00\x02"


# --- the default: off, and not turned on by the environment --------------------------------------------------------

def test_default_run_loads_no_neutrality_terms_and_says_so(world):
    repo, base, pdir, _terms = world
    commit(repo, {"notes.txt": f"mentions {AGENT_LONG} and {CORPUS_PRIVATE}\n"})
    rc, out = run_leakcheck(repo, base, pdir)
    assert rc == 0, out
    assert "NOT LOADED" in out and "RESULT: GREEN" in out


def test_ambient_environment_never_loads_neutrality_terms(world):
    repo, base, pdir, terms = world
    commit(repo, {"notes.txt": f"mentions {AGENT_LONG}\n"})
    rc, out = run_leakcheck(repo, base, pdir, env_extra={"FACTLATTICE_NEUTRALITY_TERMS": str(terms)})
    assert rc == 0, out
    assert "NOT LOADED" in out


# --- asked for: the rules fire (negative controls) -----------------------------------------------------------------

def test_optin_a_real_agent_id_in_added_text_is_red(world):
    repo, base, pdir, terms = world
    commit(repo, {"notes.txt": f"the {AGENT_LONG} wrote this\n"})
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(terms))
    assert rc == 1, out
    assert "[neutrality-agent-id]" in out and "RESULT: RED" in out


def test_optin_a_private_corpus_id_in_added_text_is_red(world):
    repo, base, pdir, terms = world
    commit(repo, {"notes.txt": f"see {CORPUS_PRIVATE} for details\n"})
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(terms))
    assert rc == 1, out
    assert "[neutrality-corpus-id]" in out


def test_optin_a_new_directory_named_for_a_private_corpus_is_red(world):
    repo, base, pdir, terms = world
    commit(repo, {f"corpora/{CORPUS_PRIVATE}/x.lts": "# clean content\n"})
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(terms))
    assert rc == 1, out
    assert "[neutrality-corpus-id]" in out


def test_optin_an_agent_id_in_a_commit_message_is_red(world):
    repo, base, pdir, terms = world
    commit(repo, {"ok.txt": "clean\n"}, message=f"fix by {AGENT_LONG}")
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(terms))
    assert rc == 1, out
    assert "commit-messages.txt" in out and "[neutrality-agent-id]" in out


def test_optin_a_stale_terms_file_refuses_and_is_not_green(world, tmp_path):
    repo, base, pdir, _terms = world
    stale = write_terms(tmp_path / "stale.json", age_seconds=7 * 3600)
    commit(repo, {"ok.txt": "clean\n"})
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(stale))
    assert rc == 1, out
    assert "stale" in out and "RESULT: GREEN" not in out


def test_optin_a_missing_terms_file_refuses(world, tmp_path):
    repo, base, pdir, _terms = world
    commit(repo, {"ok.txt": "clean\n"})
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(tmp_path / "absent.json"))
    assert rc == 1, out


# --- asked for: a corpus that already ships is not a disclosure; a private one still is ----------------------------

@needs_engine
def test_optin_a_file_added_to_a_shipped_corpus_directory_is_green(world):
    repo, base, pdir, terms = world
    commit(repo, {f"corpora/{CORPUS_SHIPPED}/b.lts": "# clean content\n"})
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(terms))
    assert rc == 0, out
    assert "RESULT: GREEN" in out
    assert "1 generated corpus id(s) exempt as shipped corpora" in out


@needs_engine
def test_optin_a_mention_of_a_shipped_corpus_in_text_is_green_but_a_private_one_beside_it_is_red(world):
    repo, base, pdir, terms = world
    commit(repo, {"notes.txt": f"see {CORPUS_SHIPPED}\n"})
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(terms))
    assert rc == 0, out
    commit(repo, {"notes2.txt": f"see {CORPUS_SHIPPED} and {CORPUS_PRIVATE}\n"})
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(terms))
    assert rc == 1, out
    assert "[neutrality-corpus-id]" in out


@needs_engine
def test_optin_a_directory_that_ships_only_at_head_is_not_exempt(world):
    """The exemption is read at the merge base: a PR cannot add a directory to launder its own id."""
    repo, base, pdir, terms = world
    commit(repo, {f"corpora/{CORPUS_PRIVATE}/x.lts": "# clean\n"})
    commit(repo, {f"corpora/{CORPUS_PRIVATE}/y.lts": "# clean\n"})
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(terms))
    assert rc == 1, out


def test_derived_registry_lists_exactly_the_corpus_directories_at_the_revision(world, tmp_path):
    repo, base, _pdir, _terms = world
    spec = importlib.util.spec_from_file_location("_leakcheck_under_test", LEAKCHECK)
    lc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lc)
    commit(repo, {f"corpora/{CORPUS_PRIVATE}/x.lts": "# clean\n"})            # added after BASE: not listed for BASE
    reg = lc.write_corpus_registry(repo, base, tmp_path / "w")
    doc = json.loads(pathlib.Path(reg).read_text(encoding="utf-8"))
    assert sorted(doc) == [CORPUS_SHIPPED]
    assert pathlib.Path(reg).parent.name == "private"                     # the guard's trunk rule: <trunk>/private/<registry file>


# --- asked for: a short id is not read out of compressed bytes, and still fires where it is real -------------------

def test_optin_a_short_id_coincidence_inside_binary_bytes_is_green(world):
    repo, base, pdir, terms = world
    commit(repo, {"img/a.bmp": b"BM" + COINCIDENCE + b"\x00" * 16})   # a known format: one with no known format is refused
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(terms))
    assert rc == 0, out


def test_optin_a_short_id_coincidence_inside_png_pixel_data_is_green(world):
    repo, base, pdir, terms = world
    commit(repo, {"img/a.png": png({}, COINCIDENCE)})
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(terms))
    assert rc == 0, out


def test_optin_a_real_short_id_in_a_text_file_is_red(world):
    repo, base, pdir, terms = world
    commit(repo, {"notes.txt": f"owner: {AGENT_SHORT.upper()}\n"})
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(terms))
    assert rc == 1, out
    assert "[neutrality-agent-id]" in out


def test_optin_a_real_short_id_in_a_png_text_chunk_is_red(world):
    repo, base, pdir, terms = world
    commit(repo, {"img/a.png": png({"tEXt": b"Author\x00" + AGENT_SHORT.upper().encode()}, COINCIDENCE)})
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(terms))
    assert rc == 1, out
    assert "[neutrality-agent-id]" in out


def test_optin_a_real_short_id_in_a_compressed_png_text_chunk_is_red(world):
    repo, base, pdir, terms = world
    body = b"Comment\x00\x00" + zlib.compress(f"written by {AGENT_SHORT.upper()} today".encode())
    commit(repo, {"img/a.png": png({"zTXt": body}, COINCIDENCE)})
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(terms))
    assert rc == 1, out


def test_optin_a_long_agent_id_inside_binary_bytes_is_still_red(world):
    repo, base, pdir, terms = world
    commit(repo, {"img/a.bmp": b"BM\x00\xff\xfe" + AGENT_LONG.encode() + b"\x00\xfe" + b"\x00" * 24})
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(terms))
    assert rc == 1, out
    assert "[neutrality-agent-id]" in out


def test_a_text_file_holding_a_nul_byte_does_not_hide_a_short_id(world):
    """Valid UTF-8 with a NUL is still text: adding a NUL must not switch the short-id rule off."""
    repo, base, pdir, terms = world
    commit(repo, {"notes.txt": f"owner: {AGENT_SHORT.upper()}\x00\n"})
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(terms))
    assert rc == 1, out


# =====================================================================================================================
# Fix round: a short id in binary bytes is a NEEDS-EYES warning (never dropped, never red); no PNG parsing in the default run
# and a capped one when asked; the leakcheck markers are not scanned. Every row of the review's table of 30 planted binary
# cases is a test with its expected outcome (red, needs-eyes, or "limit" = not decoded, a stated limit that reports nothing).
# =====================================================================================================================

SID3 = "QXZ"                 # a generated short agent id (rule written for "qxz"), upper case
SID2 = "QX"
CORPUS_SHORT = "cqk"         # a generated short CORPUS id: the same binary rule covers it
BOUND_MIB = 100              # peak memory of one guard run over the 200-chunk PNG; the unfixed guard needs 445 MB in either mode


def write_terms_with(path: pathlib.Path, agents, corpora) -> pathlib.Path:
    g = _guard()
    agents, corpora = sorted(agents), sorted(corpora)
    stamp = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
    doc = {"_header": {"generated_at": stamp, "generator": "synthetic", "sha256": g._neutrality_digest(agents, corpora, []),
                       "sources": {"hand_additions": {"synthetic": True}}},
           "agent_ids": agents, "corpus_ids": corpora, "word_ids": []}
    path.write_text(json.dumps(doc, indent=1, sort_keys=True), encoding="utf-8")
    return path


def _png_chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)


_SIG = b"\x89PNG\r\n\x1a\n"
_IHDR = _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
_IDAT = _png_chunk(b"IDAT", zlib.compress(b"\0\xff\xff\xff"))
_IEND = _png_chunk(b"IEND", b"")


def png_seq(*extra: bytes, tail: bytes = b"") -> bytes:
    return _SIG + _IHDR + b"".join(extra) + _IDAT + _IEND + tail


def _txt(k: bytes, v: bytes) -> bytes:
    return _png_chunk(b"tEXt", k + b"\0" + v)


def _ztxt(k: bytes, v: bytes) -> bytes:
    return _png_chunk(b"zTXt", k + b"\0\0" + zlib.compress(v))


def _itxt(k: bytes, v: bytes, comp: bool) -> bytes:
    return _png_chunk(b"iTXt", k + b"\0" + (b"\1" if comp else b"\0") + b"\0" + b"en\0" + b"k\0" + (zlib.compress(v) if comp else v))


def ctable_cases():
    """-> {row name: (bytes, expected outcome, note)}; the 30 rows of the review's table, with synthetic ids."""
    import gzip
    import io
    import zipfile
    z3, z2, long_id = SID3.encode(), SID2.encode(), AGENT_LONG.encode()
    c = {}
    c["01 text+1 NUL (valid UTF-8)"] = (b"hello " + z3 + b" world\0 more\n", "red", "")
    c["02 text+1 NUL + 1 latin-1 byte"] = (("caf\xe9 %s world\0 more\n" % SID3).encode("latin-1"), "needs-eyes", "")
    c["03 svg+1 NUL (valid UTF-8)"] = (b'<svg xmlns="http://www.w3.org/2000/svg"><title>' + z3 + b"</title>\0</svg>", "red", "")
    c["04 svg+NUL+latin-1 byte"] = (('<svg xmlns="http://www.w3.org/2000/svg"><title>%s caf\xe9</title>\0</svg>' % SID3).encode("latin-1"), "needs-eyes", "")
    c["05 png tEXt"] = (png_seq(_txt(b"Comment", b"made by " + z3)), "red", "")
    c["06 png zTXt"] = (png_seq(_ztxt(b"Comment", b"made by " + z3)), "red", "")
    c["07 png iTXt uncompressed"] = (png_seq(_itxt(b"Comment", b"made by " + z3, False)), "red", "")
    c["08 png iTXt compressed"] = (png_seq(_itxt(b"Comment", b"made by " + z3, True)), "red", "")
    c["09 png text AFTER IEND (trailing)"] = (png_seq(tail=b"\0\0note " + z3), "needs-eyes", "")
    c["10 png unknown ancillary chunk (prVt)"] = (png_seq(_png_chunk(b"prVt", b"made by " + z3)), "needs-eyes", "")
    c["11 png, text chunk after a damaged chunk length"] = (_SIG + _IHDR + b"\xff\xff\xff\xff" + b"junk" + _txt(b"Comment", b"by " + z3) + _IDAT + _IEND, "needs-eyes", "")
    c["12 png w/ leading junk before signature"] = (b"\0junk" + png_seq(_txt(b"Comment", b"by " + z3)), "needs-eyes", "")
    c["13 png tEXt, 2-char id"] = (png_seq(_txt(b"Comment", b"made by " + z2)), "red", "")
    c["14 png zTXt > 1MiB inflated, id past 1MiB"] = (png_seq(_ztxt(b"Comment", b"A" * (1 << 20) + b" " + z3)), "needs-eyes", "png-inflate-cap")
    c["15 png tEXt lowercase short id (rule is UPPER only)"] = (png_seq(_txt(b"Comment", SID3.lower().encode())), "limit", "")
    c["16 png eXIf"] = (png_seq(_png_chunk(b"eXIf", b"Exif\0\0by " + z3)), "red", "")
    c["17 png LONG id in tEXt"] = (png_seq(_txt(b"Comment", long_id)), "red", "")
    c["18 png LONG id in raw (non-text) bytes"] = (png_seq(_png_chunk(b"prVt", b"\0" + long_id + b"\0")), "red", "")
    c["19 binary(NUL+0xff) LONG id"] = (b"\0\xff\xfe " + long_id + b" \0\xff", "red", "")
    c["20 binary(NUL+0xff) short id"] = (b"\0\xff\xfe " + z3 + b" \0\xff", "needs-eyes", "")
    c["21 PDF uncompressed stream + binary comment + NUL stream"] = (
        b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj<</Length 40>>stream\nBT (made by " + z3 + b") Tj ET\nendstream endobj\n"
        b"2 0 obj<</Length 4>>stream\n\0\0\0\0\nendstream endobj\n%%EOF\n", "needs-eyes", "")
    c["22 PDF uncompressed, no NUL"] = (
        b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj<</Length 40>>stream\nBT (made by " + z3 + b") Tj ET\nendstream endobj\n%%EOF\n", "red", "")
    c["23 PDF Flate-compressed stream"] = (
        b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj<</Filter/FlateDecode>>stream\n" + zlib.compress(b"BT (made by " + z3 + b") Tj ET")
        + b"\nendstream endobj\n%%EOF\n", "limit", "")
    c["24 gzip'd text, short id"] = (gzip.compress(b"made by " + z3 + b"\n", mtime=0), "limit", "")
    c["25 gzip'd text, LONG id"] = (gzip.compress(b"made by " + long_id + b"\n", mtime=0), "limit", "")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.writestr("a.txt", "made by %s\n" % SID3)
    c["26 zip STORED member, short id"] = (buf.getvalue(), "needs-eyes", "")
    c["27 UTF-16LE text, short id"] = (("made by %s\n" % SID3).encode("utf-16"), "limit", "")
    c["28 JPEG COM segment, short id"] = (b"\xff\xd8\xff\xfe" + struct.pack(">H", 2 + len(z3) + 8) + b"made by " + z3 + b"\xff\xd9\0", "needs-eyes", "")
    c["29 ttf-ish binary w/ short id in name table"] = (b"\0\1\0\0\0\x0a" + b"\xff\xfe" + z3, "needs-eyes", "")
    c["30 text file w/ one invalid byte, NO NUL"] = (("caf\xe9 %s\n" % SID3).encode("latin-1"), "red", "")
    return c


def run_guard_direct(directory: pathlib.Path, work: pathlib.Path, terms=None, label="run"):
    """The guard's publication gate on `directory`, synthetic vocabulary, report written. -> (exit code, output, report dict)."""
    (work / "vocab.tsv").write_text(SYNTH_VOCAB, encoding="utf-8")
    (work / "deny.tsv").write_text(SYNTH_DENY, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("FACTLATTICE_")}
    env["FACTLATTICE_PUBLISH_VOCAB"] = str(work / "vocab.tsv")
    env["FACTLATTICE_DISCLOSURE_RULES"] = str(work / "deny.tsv")
    report = work / f"{label}.json"
    cmd = [sys.executable, "-I", str(GUARD), "--publication", str(directory), "--report", str(report)]
    if terms:
        cmd += ["--neutrality-terms", str(terms), "--require-neutrality-terms"]
    p = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=300)
    return p.returncode, p.stdout + p.stderr, json.loads(report.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def ctable(tmp_path_factory):
    work = tmp_path_factory.mktemp("ctable")
    d = work / "files"
    d.mkdir()
    cases = ctable_cases()
    names = {}
    for i, (name, (data, _expect, _note)) in enumerate(cases.items()):
        names[name] = f"f{name[:2]}.bin"
        (d / names[name]).write_bytes(data)
    terms = write_terms_with(work / "terms.json", [AGENT_LONG, SID3.lower(), SID2.lower()], [CORPUS_PRIVATE, CORPUS_SHIPPED, CORPUS_SHORT])
    opt = run_guard_direct(d, work, terms, "optin")
    dflt = run_guard_direct(d, work, None, "default")
    return cases, names, opt, dflt


def outcome(report: dict, path: str):
    red = [f for f in report["findings"] if f["path"] == path]
    eyes = [e for e in report.get("needs_eyes", {}).get("items", []) if e["path"] == path]
    if red:
        return "red", red
    if eyes:
        return "needs-eyes", eyes
    return "limit", []


@pytest.mark.parametrize("row", sorted(ctable_cases()))
def test_ctable_every_row_has_its_expected_outcome(ctable, row):
    cases, names, (rc, out, report), _dflt = ctable
    _data, expected, note = cases[row]
    got, items = outcome(report, names[row])
    assert got == expected, f"{row}: expected {expected}, got {got}\n{out}"
    if note:
        assert any(i["rule"] == note for i in items), (row, items)
    if got == "needs-eyes":
        assert items and all(i["offsets"] or i["rule"] == note for i in items)


@pytest.mark.parametrize("row", [r for r in sorted(ctable_cases()) if r[:2] in ("05", "06", "07", "08", "13", "16")])
def test_ctable_a_hit_in_a_decoded_png_text_chunk_is_red_and_not_repeated_as_needs_eyes(ctable, row):
    cases, names, (rc, out, report), _dflt = ctable
    assert [e for e in report["needs_eyes"]["items"] if e["path"] == names[row]] == []


def test_ctable_a_red_row_and_a_needs_eyes_row_are_in_the_output_and_the_summary_counts_them(ctable):
    cases, names, (rc, out, report), _dflt = ctable
    n_eyes = sum(1 for _d, e, _n in cases.values() if e == "needs-eyes")
    assert rc == 1                                           # the red rows are red
    assert "NEEDS-EYES" in out
    ne = report["needs_eyes"]
    assert ne["count"] >= n_eyes and ne["files"] == n_eyes
    assert f"NEEDS-EYES: {ne['count']} hit(s) in {ne['files']} file(s)" in out
    assert report["scope"]["neutrality_terms"] is not None
    # the id itself is never printed (it is private); the rule name is
    assert SID3 not in out and SID3 not in json.dumps(report)


def test_ctable_default_run_reports_nothing_and_has_no_needs_eyes_key(ctable):
    """No terms: no neutrality rule exists, so no row is a hit and no needs-eyes line or key appears."""
    cases, names, _opt, (rc, out, report) = ctable
    assert rc == 0, out
    assert report["findings"] == []
    assert "needs_eyes" not in report and "NEEDS-EYES" not in out


def test_ctable_a_short_corpus_id_falls_under_the_same_binary_rule(tmp_path):
    d = tmp_path / "files"
    d.mkdir()
    cid = CORPUS_SHORT.upper().encode()
    (d / "text.txt").write_bytes(b"see " + cid + b" here\n")                      # text: red
    (d / "latin.txt").write_bytes(b"caf\xe9 " + cid + b" here\0\n")              # NUL + not UTF-8: needs-eyes
    terms = write_terms_with(tmp_path / "t.json", [AGENT_LONG], [CORPUS_PRIVATE, CORPUS_SHORT])
    rc, out, report = run_guard_direct(d, tmp_path, terms)
    assert outcome(report, "text.txt")[0] == "red"
    got, items = outcome(report, "latin.txt")
    assert got == "needs-eyes" and items[0]["rule"] == "neutrality-corpus-id", (out, report)


def test_ctable_needs_eyes_alone_is_green_with_the_count_in_the_result_line(tmp_path):
    d = tmp_path / "files"
    d.mkdir()
    (d / "a.bin").write_bytes(b"\0\xff\xfe " + SID3.encode() + b" \0\xff")
    (d / "b.txt").write_text("clean\n", encoding="utf-8")
    terms = write_terms_with(tmp_path / "t.json", [AGENT_LONG, SID3.lower()], [CORPUS_PRIVATE])
    rc, out, report = run_guard_direct(d, tmp_path, terms)
    assert rc == 0 and report["result"] == "green" and report["findings"] == [], out
    assert "RESULT: green" in out and "NEEDS-EYES: 1 hit(s) in 1 file(s)" in out
    assert [i["path"] for i in report["needs_eyes"]["items"]] == ["a.bin"]


# --- the same through leakcheck: the summary line, the report, the exit code -----------------------------------------

def test_ctable_leakcheck_names_needs_eyes_in_its_result_line_and_report(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    base = commit(repo, {"README.md": "clean\n"}, "base")
    commit(repo, {"img/a.bmp": b"BM\0\xff\xfe " + SID3.encode() + b" \0\xff" + b"\0" * 24})
    pdir = tmp_path / "private"
    pdir.mkdir()
    (pdir / "publish-vocabulary.tsv").write_text(SYNTH_VOCAB, encoding="utf-8")
    (pdir / "disclosure-denylist.tsv").write_text(SYNTH_DENY, encoding="utf-8")
    terms = write_terms_with(tmp_path / "t.json", [AGENT_LONG, SID3.lower()], [CORPUS_PRIVATE])
    rep = tmp_path / "rep.json"
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(terms), "--report", str(rep))
    assert rc == 0, out
    assert "[leakcheck] RESULT: GREEN" in out and "NEEDS-EYES: 1" in out.splitlines()[-1], out
    doc = json.loads(rep.read_text(encoding="utf-8"))
    assert doc["guard"]["needs_eyes"]["count"] == 1 and SID3 not in json.dumps(doc)


# --- N2: no PNG parsing in the default run; a cap and a memory bound when asked --------------------------------------

def many_chunk_png(n=200) -> bytes:
    """The review's bomb: n zTXt chunks of about 1 KB each, each inflating to 1 MiB."""
    body = zlib.compress(b"A" * (1 << 20), 9)
    return png_seq(*[_png_chunk(b"zTXt", b"k%d\0\0" % i + body) for i in range(n)])


_RSS_WRAPPER = ("import resource, subprocess, sys\n"
                "p = subprocess.run(sys.argv[1:], capture_output=True, text=True)\n"
                "sys.stdout.write(p.stdout); sys.stderr.write(p.stderr)\n"
                "r = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss\n"
                "print('PEAK_RSS_BYTES', r if sys.platform == 'darwin' else r * 1024, file=sys.stderr)\n"
                "sys.exit(p.returncode)\n")


def peak_rss_mib(cmd, env) -> tuple:
    p = subprocess.run([sys.executable, "-I", "-c", _RSS_WRAPPER, *cmd], capture_output=True, text=True, env=env, timeout=300)
    line = [x for x in p.stderr.splitlines() if x.startswith("PEAK_RSS_BYTES")]
    assert line, p.stderr
    return int(line[-1].split()[1]) / (1 << 20), p.stdout + p.stderr


@pytest.mark.parametrize("mode", ["default", "optin"])
def test_png_200_chunk_bomb_stays_under_the_memory_bound(tmp_path, mode):
    d = tmp_path / "files"
    d.mkdir()
    data = many_chunk_png(200)
    assert len(data) < 400_000                      # the review's 211 KB file
    (d / "bomb.png").write_bytes(data)
    (tmp_path / "vocab.tsv").write_text(SYNTH_VOCAB, encoding="utf-8")
    (tmp_path / "deny.tsv").write_text(SYNTH_DENY, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("FACTLATTICE_")}
    env["FACTLATTICE_PUBLISH_VOCAB"] = str(tmp_path / "vocab.tsv")
    env["FACTLATTICE_DISCLOSURE_RULES"] = str(tmp_path / "deny.tsv")
    cmd = [sys.executable, "-I", str(GUARD), "--publication", str(d), "--report", str(tmp_path / "r.json")]
    if mode == "optin":
        terms = write_terms_with(tmp_path / "t.json", [AGENT_LONG, SID3.lower()], [CORPUS_PRIVATE])
        cmd += ["--neutrality-terms", str(terms), "--require-neutrality-terms"]
    mib, out = peak_rss_mib(cmd, env)
    assert mib < BOUND_MIB, f"{mode}: peak {mib:.0f} MiB, bound {BOUND_MIB} MiB\n{out}"
    report = json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))
    if mode == "optin":
        items = report["needs_eyes"]["items"]
        assert any(i["path"] == "bomb.png" and i["rule"] == "png-inflate-cap" for i in items), items     # the cap is a line, not a silent stop
        assert "bomb.png" in out and "png-inflate-cap" in out
    else:
        assert "needs_eyes" not in report


def test_png_default_run_does_not_parse_a_png_at_all(tmp_path, monkeypatch):
    g = _guard()

    def boom(*_a, **_k):
        raise AssertionError("a PNG was parsed in a run with no short generated rule")
    for name in ("_png_text", "_png_scan"):
        monkeypatch.setattr(g, name, boom, raising=False)
    (tmp_path / "a.png").write_bytes(png_seq(_txt(b"Comment", b"hello")))
    rules = list(g.BUILTIN_RULES)
    findings, scanned = g.scan_tree(rules, tmp_path, [])
    assert scanned == 1 and findings == []


def test_png_text_is_parsed_only_when_a_short_generated_rule_exists(tmp_path, monkeypatch):
    """Opt-in with LONG ids only: still no parse (nothing would use it)."""
    g = _guard()
    calls = []
    real = getattr(g, "_png_scan", None)
    if real is None:
        pytest.fail("the guard has no _png_scan")
    monkeypatch.setattr(g, "_png_scan", lambda *a, **k: calls.append(1) or real(*a, **k))
    terms = write_terms_with(tmp_path / "t.json", [AGENT_LONG], [CORPUS_PRIVATE])
    nl = g.load_neutrality(str(terms), None, tmp_path)
    assert nl.state == "loaded"
    (tmp_path / "a.png").write_bytes(png_seq(_txt(b"Comment", b"hello")))
    g.scan_tree(list(g.BUILTIN_RULES) + nl.rules, tmp_path, [])
    assert calls == []
    terms2 = write_terms_with(tmp_path / "t2.json", [AGENT_LONG, SID3.lower()], [CORPUS_PRIVATE])
    nl2 = g.load_neutrality(str(terms2), None, tmp_path)
    g.scan_tree(list(g.BUILTIN_RULES) + nl2.rules, tmp_path, [])
    assert calls == [1]


# --- N3: the markers leakcheck writes are not scanned, and a path the PR did not change is never a finding -----------

def _marker_world(tmp_path):
    """A base that ships corpora/<DIR>/a.lts, where DIR is ALSO a generated agent id (the review's un-reproduced case)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    base = commit(repo, {"corpora/zz-shipped-dir/a.lts": "# synthetic\n", "corpora/other-dir/b.lts": "# synthetic\n", "README.md": "clean\n"}, "base")
    pdir = tmp_path / "private"
    pdir.mkdir()
    (pdir / "publish-vocabulary.tsv").write_text(SYNTH_VOCAB, encoding="utf-8")
    (pdir / "disclosure-denylist.tsv").write_text(SYNTH_DENY, encoding="utf-8")
    return repo, base, pdir, write_terms_with(tmp_path / "t.json", ["zz-shipped-dir", AGENT_LONG], [CORPUS_PRIVATE])


def test_marker_a_term_equal_to_a_shipped_directory_name_gives_no_finding_for_an_untouched_directory(tmp_path):
    repo, base, pdir, terms = _marker_world(tmp_path)
    commit(repo, {"README.md": "still clean\n"})
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(terms))
    assert rc == 0, out
    assert "RESULT: GREEN" in out and "[neutrality-agent-id]" not in out
    assert "shipped-not-scanned" in out and "_shipped-at-base-" in out          # the exemption is visible in the scope line, not silent


def test_marker_a_path_the_pr_changed_in_that_directory_is_still_a_finding(tmp_path):
    repo, base, pdir, terms = _marker_world(tmp_path)
    commit(repo, {"corpora/zz-shipped-dir/new.lts": "# synthetic\n"})
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(terms))
    assert rc == 1, out
    assert "[neutrality-agent-id]" in out


def test_marker_a_pr_cannot_launder_a_path_by_naming_a_file_like_the_marker(tmp_path):
    """The marker's name is made fresh for the run: a PR file with the old fixed name is scanned like any other."""
    repo, base, pdir, terms = _marker_world(tmp_path)
    commit(repo, {"corpora/zz-shipped-dir/_shipped-at-base.lts": ""})
    rc, out = run_leakcheck(repo, base, pdir, "--neutrality-terms", str(terms))
    assert rc == 1, out
