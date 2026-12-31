"""No device MAC address may be published, except RFC 7042 documentation MACs.

Every tracked text file (`git ls-files`, from the repo root) is scanned for:

  A. a 6-octet MAC written with ':' or '-' separators, and
  B. a bare 12-hex-digit token (the form esptool's `mac=` line, PlatformIO dump file
     names and native-USB serials take), and
  C. an elided MAC tail: an ellipsis then three colon-separated octets (how docs quote
     the octets a device id is derived from). Only tails that begin "00:53:" pass.

  D. a MAC behind a name prefix, i.e. right after a hyphen that follows a letter or
     digit (`cio-ctrl-<mac>`, `node-cio-ctrl-<mac>:`, `cio-ctrl-<mac>-serial.log`,
     `src:cio-ctrl-<mac>`). Any punctuation may stand before the prefix and after the
     MAC (: - . _ , quotes, slash, end of line); a letter or digit may not.
     - Behind the project's own id prefixes (PROJECT_PREFIXES) and behind any other
       prefix that has a word `cio-`, every 12-hex tail is a MAC.
     - Behind any other prefix a bare 12-hex tail counts only when it has at least one
       letter a-f AND one digit, the word before it is not in HASH_WORDS (build, commit,
       git, sha, ...), and the prefix does not end in the first four groups of a UUID.
     - Six pairs with ':' or '-' count behind any prefix.
     What this lets through: behind an unknown prefix, a bare tail of only digits
     (`ticket-202612301912`) or only letters a-f, a tail behind a hash word
     (`build-<git id>`), a tail that ends a UUID, a MAC glued to the prefix without a
     hyphen, and a MAC followed directly by a letter or digit.

Anything outside 00:00:5E:00:53:00/24 (RFC 7042 section 2.1.2, the documentation range)
fails. Form A, and a separated MAC behind a prefix, have no allowlist. Form B has a small reviewed allowlist of tokens that are
NOT MACs (each one named with its reason, by a hash of the token so this file does
not repeat it). A failure message names only the file, line and column: never the token, and never a
hash of it (48 bits with a known vendor prefix is cheap to brute-force), so a failing
run cannot re-leak what it found.
"""
from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

DOC_RANGE = re.compile(r"^00[:-]?00[:-]?5e[:-]?00[:-]?53[:-]?[0-9a-f]{2}$", re.I)

SEPARATED = re.compile(
    r"(?<![0-9A-Fa-f:-])[0-9A-Fa-f]{2}([:-])(?:[0-9A-Fa-f]{2}\1){4}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:-])")
TAIL3 = re.compile(r"(?:\u2026|\.\.\.)\s?([0-9A-Fa-f]{2}:[0-9A-Fa-f]{2}:[0-9A-Fa-f]{2})(?![0-9A-Fa-f:])")
BARE12 = re.compile(r"(?<![0-9A-Za-z.-])[0-9A-Fa-f]{12}(?![0-9A-Za-z-])")

# The project's own client-id prefixes: ONE list. Any other prefix with a word "cio-" is
# treated the same way.
PROJECT_PREFIXES = ("cio-ctrl-", "cio-react-", "cio-fp-s3-")
# Words that stand before hashes and dates, not before MACs.
HASH_WORDS = {"build", "commit", "git", "sha", "sha256", "digest", "backup", "rev", "hash"}

_PAIRS = r"[0-9A-Fa-f]{2}(?P<sep>[:-])(?:[0-9A-Fa-f]{2}(?P=sep)){4}[0-9A-Fa-f]{2}"
PREFIXED = re.compile(
    r"(?<=[0-9A-Za-z]-)(?P<mac>" + _PAIRS + r"|[0-9A-Fa-f]{12})(?![0-9A-Za-z])")
_PREFIX_BACK = re.compile(r"[0-9A-Za-z]+(?:-[0-9A-Za-z]+)*$")
# made-up test uuids use letters beyond f (gggggggg-6666-...), so the head takes [0-9a-z]
UUID_HEAD = re.compile(r"(?:^|-)[0-9a-z]{8}-[0-9a-z]{4}-[0-9a-z]{4}-[0-9a-z]{4}$", re.I)

# Form B tokens that are reviewed NOT to be MACs: (path, sha256(lowercase token)[:16]) -> reason.
ALLOWED_BARE12 = {
    ("compose_projects/intelligence/tools/beepout_viewer_launcher.py", "ce0fc87461c4ff05"):
        "a made-up test digest checked in a self-test",
    ("docs/architecture/GIT-MODEL-git-expert-verdict-2026-08-17.md", "2707d164e67e4fb8"):
        "a git commit id (12-char abbreviation)",
    ("docs/architecture/GIT-MODEL-git-expert-verdict-2026-08-17.md", "d4a9ae85e75cfc5c"):
        "a git commit id (12-char abbreviation)",
    ("firmware/can_filter_bench/src/main.cpp", "d4c1fbf464f5b339"):
        "the hex-letter character set passed to strpbrk",
    ("python/composeio/render/engine/parts/svg/esp32-s3-supermini.fzp.xml", "1e6990b9a7c2332b"):
        "a token inside a shop URL's query string",
    ("services/fingerprint_service/tests/test_integration.py", "bde81e9384b7848e"):
        "a made-up template uuid in a test",
    ("spec/01-composeio-bus-protocol.smd", "7f3820bf849e8b65"):
        "a byte count (disk_free_bytes) in an example payload",
}
# Whole files whose 12-hex runs are reviewed generated data, never addresses.
ALLOWED_BARE12_FILES = {
    "python/composeio/render/font_atlas_data.json": "generated glyph bitmaps (bitmap_hex rows)",
}


def _h(token: str) -> str:
    return hashlib.sha256(token.lower().encode()).hexdigest()[:16]


def _text_files():
    out = subprocess.run(["git", "ls-files", "-z"], cwd=REPO, capture_output=True, check=True).stdout
    names = [n for n in out.decode().split("\0") if n]
    assert len(names) > 1000, f"only {len(names)} tracked files: not the repo root?"
    for name in names:
        p = REPO / name
        if not p.is_file() or p.is_symlink():
            continue
        data = p.read_bytes()
        if b"\0" in data[:8192]:
            continue
        yield name, data.decode("utf-8", "replace")


def _is_project_prefix(chain):
    low = "-" + chain.lower() + "-"
    return "-cio-" in low or any("-" + p in low for p in PROJECT_PREFIXES)


def prefixed_macs(line):
    """Form D: (column, token, separated) of each MAC behind a name prefix in one line."""
    found = []
    for m in PREFIXED.finditer(line):
        mac = m.group("mac")
        back = _PREFIX_BACK.search(line[:m.start() - 1])
        if not back:
            continue
        chain = back.group(0)
        separated = m.group("sep") is not None
        if not separated and not _is_project_prefix(chain):
            mixed = re.search(r"[a-fA-F]", mac) and re.search(r"[0-9]", mac)
            if (not mixed or chain.lower().split("-")[-1] in HASH_WORDS
                    or UUID_HEAD.search(chain)):
                continue
        found.append((m.start("mac") + 1, mac, separated))
    return found


def _present_bare(name, text):
    """(name, hash) of each token an allowlist entry could stand for, bare or prefixed."""
    for line in text.splitlines():
        for m in BARE12.finditer(line):
            yield name, _h(m.group(0))
        for _col, tok, separated in prefixed_macs(line):
            if not separated:
                yield name, _h(tok)


def _bare_hits(name, ln, line):
    """Forms B and D for one line: a prefixed MAC, then a bare 12-hex token."""
    hits = []
    for col, tok, separated in prefixed_macs(line):
        if not (DOC_RANGE.match(tok) or (not separated and (name, _h(tok)) in ALLOWED_BARE12)):
            hits.append(f"{name}:{ln}:{col}: MAC behind a prefix")
    for m in BARE12.finditer(line):
        tok = m.group(0)
        if not (DOC_RANGE.match(tok) or (name, _h(tok)) in ALLOWED_BARE12):
            hits.append(f"{name}:{ln}:{m.start() + 1}: bare 12-hex token")
    return hits


def scan_text(name, text):
    hits = []
    for ln, line in enumerate(text.splitlines(), 1):
        for m in SEPARATED.finditer(line):
            if not DOC_RANGE.match(m.group(0)):
                hits.append(f"{name}:{ln}:{m.start() + 1}: separated MAC")
        for m in TAIL3.finditer(line):
            if not m.group(1).lower().startswith("00:53:"):
                hits.append(f"{name}:{ln}:{m.start() + 1}: elided MAC tail")
        if name not in ALLOWED_BARE12_FILES:
            hits += _bare_hits(name, ln, line)
    return hits


def find_macs():
    hits, scanned = [], 0
    for name, text in _text_files():
        scanned += 1
        hits += scan_text(name, text)
    return hits, scanned


def test_no_device_mac_outside_the_documentation_range():
    hits, scanned = find_macs()
    assert scanned > 1000, f"scanned only {scanned} text files"
    assert not hits, (
        "device MAC-shaped values found; replace each with an RFC 7042 documentation MAC "
        "(00:00:5E:00:53:xx), or, if it is truly not a MAC, add it to ALLOWED_BARE12 with a "
        "reason:\n  " + "\n  ".join(hits))


def test_allowlist_entries_are_still_present():
    """A stale allowlist entry is a hole waiting for a new token: remove it."""
    present = set()
    for name, text in _text_files():
        present.update(_present_bare(name, text))
    stale = sorted(k for k in ALLOWED_BARE12 if k not in present)
    assert not stale, f"allowlist entries no longer in the tree: {stale}"


def test_the_scanner_can_fail():
    """Negative control: each form is caught, documentation MACs are not."""
    octets = ["1c", "2b", "3a", "4d", "5e", "6f"]        # assembled at run time, so this
    colon, dash, bare = ":".join(octets), "-".join(octets).upper(), "".join(octets)  # file holds no MAC
    sample = f"a {colon} b {dash} c mac={bare} d board_{bare}.bin"
    assert len(TAIL3.findall("\u2026" + colon[9:] + " ..." + colon[9:])) == 2
    doc_tail = "\u2026" + ":".join(["00", "53", "03"])
    assert TAIL3.findall(doc_tail)[0].startswith("00:53:")
    assert len(SEPARATED.findall(sample)) == 2
    assert len([t for t in BARE12.findall(sample) if not DOC_RANGE.match(t)]) == 2
    ok = "00:00:5E:00:53:03 00-00-5e-00-53-02 mac=00005e005305"
    assert all(DOC_RANGE.match(m.group(0)) for m in SEPARATED.finditer(ok))
    assert all(DOC_RANGE.match(t) for t in BARE12.findall(ok))
    assert not BARE12.findall("e1a82ba7-0c99-4f14-a7c9-4e7c40b1d0fc")   # a uuid tail is not a MAC


def _parts():
    """Made-up, real-shaped MACs built from parts, so this file holds none."""
    octets = ["1c", "2b", "3a", "4d", "5e", "6f"]
    return octets, "".join(octets), ":".join(octets), "-".join(octets)


def _forms():
    _o, bare, colon, dash = _parts()
    return [bare, bare.upper(), colon, colon.upper(), dash, dash.upper()]


def _kinds(text):
    return {h.split(": ", 1)[1] for h in scan_text("t.txt", text)}


def test_a_mac_behind_a_prefix_turns_the_scan_red(tmp_path):
    prefixes = list(PROJECT_PREFIXES) + ["zz-quux-", "dev-", "X9-node-", "c3-", "ab12-"]
    for pre in prefixes:
        for f in _forms():
            line = f"id {pre}{f} end"
            assert scan_text("t.txt", line), f"not caught: prefix {pre!r} form {len(f)}"
            assert prefixed_macs(line), f"form D missed: prefix {pre!r} form {len(f)}"
    planted = tmp_path / "planted.txt"
    planted.write_text("client cio-ctrl-" + _parts()[1] + "\n")
    assert scan_text("planted.txt", planted.read_text())


def test_punctuation_around_a_prefixed_mac_does_not_hide_it():
    befores = ["", "- node-", "src:", "log.", "x_", ",", '"', "'", "/", "(", "["]
    afters = ["", ":", ": connected", "-serial.log", ".", "_x", ",", '"', "'", "/", ")"]
    for pre in PROJECT_PREFIXES:
        for f in _forms():
            for b in befores:
                for a in afters:
                    line = f"{b}{pre}{f}{a}"
                    assert prefixed_macs(line), f"not caught: {b!r} {pre!r} {len(f)} {a!r}"
    # behind a project prefix even a tail of only digits is a MAC, whatever stands before it
    digits = "2026" + "1230" + "1912"
    for b in befores:
        for pre in PROJECT_PREFIXES:
            assert prefixed_macs(f"{b}{pre}{digits}:"), (b, pre)
    # shapes of the real documents
    bare = _parts()[1]
    for line in (f"- node-cio-ctrl-{bare}: MEASURED", f"cio-ctrl-{bare}-serial.log",
                 f"src:cio-ctrl-{bare}", f"cio-ctrl-{bare}"):
        assert scan_text("t.txt", line), line
    # a letter or digit next to the MAC means it is not a MAC
    assert not scan_text("t.txt", f"cio-ctrl-{bare}a")
    assert not scan_text("t.txt", f"cio-ctrl-{bare[:11]}")


def test_every_loop_of_scan_text_has_a_control():
    """Each kind of hit comes from its own loop; emptying any one loop turns one line red."""
    octets, bare, colon, dash = _parts()
    assert _kinds(f"a {colon} b") == {"separated MAC"}
    assert _kinds("see \u2026" + colon[9:]) == {"elided MAC tail"}
    assert _kinds(f"mac={bare}") == {"bare 12-hex token"}
    assert _kinds(f"cio-ctrl-{bare}") == {"MAC behind a prefix"}
    assert _kinds(f"dev-{colon}") == {"MAC behind a prefix"}


def test_the_prefix_rule_has_its_controls():
    """The width of form D: what is a MAC behind a prefix, and what is not."""
    bare = _parts()[1]
    digits, letters = "2026" + "1230" + "1912", "deca" + "defa" + "cade"
    # project prefixes: every 12-hex tail, mixed or not
    for pre in PROJECT_PREFIXES + ("cio-new-thing-",):
        for tail in (bare, digits, letters):
            assert scan_text("t.txt", pre + tail), (pre, tail)
    # unknown prefix: only a tail with a letter AND a digit
    assert scan_text("t.txt", "zz-" + bare)
    assert not scan_text("t.txt", "ticket-" + digits)
    assert not scan_text("t.txt", "zz-" + letters)
    # words for hashes and dates
    for w in sorted(HASH_WORDS):
        assert not scan_text("t.txt", f"{w}-{bare}"), w
        assert not scan_text("t.txt", f"x-{w}-{bare}"), w
    # six pairs count behind any prefix, a hash word included
    for w in ("build", "ticket", "zz"):
        assert scan_text("t.txt", f"{w}-{_parts()[2]}"), w
        assert scan_text("t.txt", f"{w}-{_parts()[3]}"), w
    # the end of a UUID is not a MAC; behind a project prefix it still is
    assert not scan_text("t.txt", "e1a82ba7-0c99-4f14-a7c9-" + bare)
    assert scan_text("t.txt", "cio-e1a82ba7-0c99-4f14-a7c9-" + bare)


def test_an_allowlisted_false_alarm_behind_a_prefix_passes(monkeypatch):
    """What the failure message tells a developer to do must work."""
    bare = _parts()[1]
    text = "build-x-" + bare.replace("1c", "9a", 1) + "\n"   # a mixed tail, unknown prefix
    tok = re.search(r"[0-9a-f]{12}", text).group(0)
    assert scan_text("t.txt", text)
    monkeypatch.setitem(ALLOWED_BARE12, ("t.txt", _h(tok)), "test entry")
    assert not scan_text("t.txt", text)
    assert ("t.txt", _h(tok)) in set(_present_bare("t.txt", text))   # so it is not stale


def test_a_separated_mac_behind_a_prefix_cannot_be_allowlisted(monkeypatch):
    colon = _parts()[2]
    for tok in (colon, _parts()[3]):
        monkeypatch.setitem(ALLOWED_BARE12, ("t.txt", _h(tok)), "test entry")
        assert scan_text("t.txt", "dev-" + tok)


def test_documentation_macs_behind_a_prefix_stay_green():
    doc = ["00", "00", "5E", "00", "53", "07"]
    for pre in list(PROJECT_PREFIXES) + ["zz-quux-", "node-cio-ctrl-"]:
        for f in ["".join(doc), "".join(doc).lower(), ":".join(doc), "-".join(doc).lower()]:
            assert not scan_text("t.txt", f"{pre}{f}"), (pre, f)
            assert not scan_text("t.txt", f"x {pre}{f}: ok"), (pre, f)


def test_hex_lookalikes_behind_a_hyphen_stay_green():
    uuid = "e1a82ba7-0c99-4f14-a7c9-4e7c40b1d0fc"
    controls = [
        "commit " + "9fceb02d0ae598e95dc970b74767f19372d61af8",
        "uuid " + uuid,
        "id-" + uuid,
        "session-" + uuid.upper(),
        "x-" + "gggggggg-6666-6666-6666-" + "ab" * 6 + ".jsonl",
        "sha256 " + "a" * 64,
        "sha256-" + "ab12" * 16,
        "sha256:" + "ab12" * 16,
        "sha256-" + "ab12" * 3,
        "build-" + "9fce" + "b02d" + "0ae5",
        "backup-202612301912",
        "ticket-123456789012",
        "bad-face-cafe-feed-dead-beef",
        "decade-facade-deface",
        "v1.2.3-rc1 release-2026-12-30",
        "firmware-1.2.3-build45",
        "cio-ctrl-db1c",
        "cio-ctrl-db1c3a",
        "cio-ctrl-" + "ab" * 7,
        "cio-ctrl-c3 cio-reactive-c3",
    ]
    for c in controls:
        assert not scan_text("t.txt", c), c
        assert not prefixed_macs(c), c
