"""A line exception of the leak check: one exact line of one exact file, named by the SHA-256 of its text.

tools/leakcheck_structural_line_exceptions.tsv lets the scan skip ONE line in ONE file (the copyright line of a licence text that has to be
copied word for word). Everything else must still be found: another address in the same file, the same line in another file, a changed line,
and a blob that is also published under a path that has no exception. The first group of tests uses made-up terms; the last uses the real
structural rules and the real exception file against the real cyd/NOTICE line.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


R = _load(HERE / "_leakcheck_repo.py", "_composeio_leakcheck_repo_for_line_exceptions")
TOOLS = R.REPO / "tools"
SCAN = TOOLS / "publication_scan.py"
LINE_FILE = TOOLS / "leakcheck_structural_line_exceptions.tsv"

# one structural rule and one rule that is not structural; both made up
TERMS = ("(?i)zorblaxcorp\tZorblaxCorp\tmade up, structural\tstructural-made-up\n"
         "(?i)quuxcorp\tQuuxCorp\tmade up, a private-term kind of rule\tmade-up-term\n")
LINE = "Copyright zorblaxcorp the first"
OTHER = "Copyright zorblaxcorp the second"


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def run(tmp, files, rows, terms=TERMS, terms_file=None, scoped_paths=()):
    """-> (exit code, report) of one tree scan of `files` with the line exceptions `rows` ([(path, text, reason)] or raw text);
    `scoped_paths` are paths that also get a row in the scoped (structural-rules-only) exceptions file, by the blob they hold."""
    s = R.Scratch(tmp)
    a, _b = s.planted(files)
    exc = pathlib.Path(tmp) / "line-exceptions.tsv"
    exc.write_text(rows if isinstance(rows, str) else "".join(f"{p}\t{sha(t)}\tmade up\n" for p, t in rows), encoding="utf-8")
    if terms_file is None:
        terms_file = pathlib.Path(tmp) / "terms.tsv"
        terms_file.write_text(terms, encoding="utf-8")
    report = pathlib.Path(tmp) / "report.json"
    cmd = [sys.executable, "-I", str(SCAN), "--repo", str(s.path), "--report", str(report), "--tree", a, "--terms", str(terms_file),
           "--scoped-rule-prefix", "structural-", "--line-exceptions", str(exc)]
    if scoped_paths:
        rows_ = ""
        for path in scoped_paths:
            blob = subprocess.run(["git", "-C", str(s.path), "rev-parse", f"{a}:{path}"], capture_output=True, text=True, env=s.env).stdout.strip()
            rows_ += f"{path}\t{blob}\tmade up\n"
        scoped = pathlib.Path(tmp) / "scoped.tsv"
        scoped.write_text(rows_, encoding="utf-8")
        cmd += ["--scoped-exceptions", str(scoped)]
    proc = subprocess.run(cmd, capture_output=True, env=s.env, timeout=300)
    doc = json.loads(report.read_text(encoding="utf-8")) if report.exists() else {}
    return proc.returncode, doc, (proc.stdout + proc.stderr).decode("utf-8", errors="replace")


def places(doc):
    return [f["where"].split(" ", 2)[2] for f in doc.get("findings", [])]      # "path #N <name>:<line>" without the number of the path


def test_the_named_line_of_the_named_file_passes_and_is_reported(tmp_path):
    rc, doc, out = run(tmp_path, {b"cyd/N": (LINE + "\nclean\n").encode()}, [("cyd/N", LINE)])
    assert rc == 0, out
    assert len(doc["line_exceptions_used"]) == 1, doc


def test_another_structural_hit_in_the_same_file_is_still_found(tmp_path):
    rc, doc, out = run(tmp_path, {b"cyd/N": f"{LINE}\n{OTHER}\n".encode()}, [("cyd/N", LINE)])
    assert rc != 0 and places(doc) == ["cyd/N:2"], (out, doc)


def test_the_same_line_in_another_file_is_still_found(tmp_path):
    rc, doc, out = run(tmp_path, {b"cyd/N": (LINE + "\n").encode(), b"cyd/M": (LINE + "\nmore\n").encode()}, [("cyd/N", LINE)])
    assert rc != 0 and places(doc) and all(p.startswith("cyd/M") for p in places(doc)), (out, doc)


def test_the_same_blob_under_a_path_without_an_exception_is_read_in_full(tmp_path):
    same = (LINE + "\n").encode()
    rc, doc, out = run(tmp_path, {b"cyd/N": same, b"docs/copy": same}, [("cyd/N", LINE)])
    assert rc != 0 and places(doc), (out, doc)


def test_a_blob_that_is_also_at_a_scoped_exception_path_is_still_read_by_the_structural_rules(tmp_path):
    # the same bytes at the line-exception path and at a path that a person read (a scoped exception): the scoped exception
    # must not reduce the rules for the line-exception path, so the second address on its own line is found there
    same = f"{LINE}\n{OTHER}\n".encode()
    control = tmp_path / "control"
    control.mkdir()
    rc, doc, out = run(control, {b"cyd/N": same}, [("cyd/N", LINE)])
    assert rc != 0 and places(doc) == ["cyd/N:2"], (out, doc)                  # without the scoped row: found
    rc, doc, out = run(tmp_path, {b"cyd/N": same, b"docs/read-by-a-person": same}, [("cyd/N", LINE)], scoped_paths=["docs/read-by-a-person"])
    assert rc != 0 and "cyd/N:2" in places(doc), (out, doc)                     # with it: still found


def test_a_changed_line_is_found(tmp_path):
    for n, changed in enumerate((LINE + " ", LINE + "x", " " + LINE, LINE.replace("first", "First"))):
        sub = tmp_path / f"v{n}"
        sub.mkdir()
        rc, doc, out = run(sub, {b"cyd/N": (changed + "\n").encode()}, [("cyd/N", LINE)])
        assert rc != 0 and places(doc) == ["cyd/N:1"], (changed, out, doc)


def test_no_rule_reads_the_named_line_whatever_its_name(tmp_path):
    both = "Copyright zorblaxcorp quuxcorp"
    rc, doc, out = run(tmp_path, {b"cyd/N": (both + "\n").encode()}, [("cyd/N", both)])
    assert rc == 0, (out, doc)                                  # a structural rule and a rule of another name: neither reads it
    sub = tmp_path / "other"
    sub.mkdir()
    rc, doc, out = run(sub, {b"cyd/N": (both + "\nquuxcorp again\n").encode()}, [("cyd/N", both)])
    assert rc != 0 and [f["rule"] for f in doc["findings"]] == ["made-up-term"] and places(doc) == ["cyd/N:2"], (out, doc)


def test_a_line_that_wraps_into_the_named_one_is_not_a_way_round(tmp_path):
    # the line before the named one holds a structural term of its own: it is found, joined with the named line or not
    rc, doc, out = run(tmp_path, {b"cyd/N": f"{OTHER}\n{LINE}\n".encode()}, [("cyd/N", LINE)])
    assert rc != 0 and "cyd/N:1" in places(doc), (out, doc)


def test_a_malformed_exceptions_file_is_a_refusal(tmp_path):
    for n, bad in enumerate(("cyd/N\tnot-a-hash\twhy\n", f"cyd/N\t{sha(LINE)}\n", f"cyd/N\t{sha(LINE).upper()}\twhy\n")):
        sub = tmp_path / f"b{n}"
        sub.mkdir()
        rc, doc, out = run(sub, {b"cyd/N": (LINE + "\n").encode()}, bad)
        assert rc != 0, out
        assert "line exceptions file" in out, out


# ---- the real files -----------------------------------------------------------------------------------------------------------------

def _real_structural_terms(tmp):
    leakcheck = _load(TOOLS / "leakcheck.py", "_leakcheck_for_line_exceptions")
    return leakcheck.structural_terms(tmp)


def _real_notice_line():
    """The licence's copyright line as cyd/NOTICE holds it: found by its hash, so that no test file holds the address."""
    wanted = [row.split("\t")[1] for row in LINE_FILE.read_text(encoding="utf-8").splitlines() if row and not row.startswith("#")]
    assert len(wanted) == 1, "the file names exactly one line"
    lines = [ln for ln in (R.REPO / "cyd" / "NOTICE").read_text(encoding="utf-8").splitlines() if sha(ln) == wanted[0]]
    assert len(lines) == 1, "cyd/NOTICE holds that line exactly once"
    return lines[0]


def _real_run(tmp, files):
    s = R.Scratch(tmp)
    a, _b = s.planted(files)
    terms = _real_structural_terms(tmp)
    report = pathlib.Path(tmp) / "report.json"
    cmd = [sys.executable, "-I", str(SCAN), "--repo", str(s.path), "--report", str(report), "--tree", a, "--terms", str(terms),
           "--scoped-rule-prefix", "structural-", "--line-exceptions", str(LINE_FILE)]
    proc = subprocess.run(cmd, capture_output=True, env=s.env, timeout=300)
    return proc.returncode, json.loads(report.read_text(encoding="utf-8")), (proc.stdout + proc.stderr).decode("utf-8", errors="replace")


def test_the_exceptions_file_holds_exactly_one_row_for_the_notice_line():
    rows = [r.split("\t") for r in LINE_FILE.read_text(encoding="utf-8").splitlines() if r.strip() and not r.startswith("#")]
    assert len(rows) == 1, "a second row is a change to what the gate lets through: it needs its own owner decision and this test changed"
    assert rows[0][0] == "cyd/NOTICE" and len(rows[0]) == 3


def test_the_real_line_is_an_address_and_the_real_file_passes(tmp_path):
    line = _real_notice_line()
    assert "@" in line                                           # the exception is needed: without it the structural rules find the line
    notice = (R.REPO / "cyd" / "NOTICE").read_bytes()
    rc, doc, out = _real_run(tmp_path, {b"cyd/NOTICE": notice})
    assert rc == 0, out
    sub = tmp_path / "without"
    sub.mkdir()
    empty = sub / "empty.tsv"
    empty.write_text("# no rows\n", encoding="utf-8")
    s = R.Scratch(sub)
    a, _b = s.planted({b"cyd/NOTICE": notice})
    terms = _real_structural_terms(sub)
    proc = subprocess.run([sys.executable, "-I", str(SCAN), "--repo", str(s.path), "--tree", a, "--terms", str(terms),
                           "--scoped-rule-prefix", "structural-", "--line-exceptions", str(empty)], capture_output=True, env=s.env, timeout=300)
    assert proc.returncode != 0


def test_the_real_exception_does_not_cover_another_address_another_file_or_a_changed_line(tmp_path):
    line = _real_notice_line()
    notice = (R.REPO / "cyd" / "NOTICE").read_text(encoding="utf-8")
    stranger = "@".join(("someone", ".".join(("mailhost", "org"))))
    cases = {
        "another address in cyd/NOTICE": {b"cyd/NOTICE": (notice + f"\nContact {stranger}\n").encode()},
        "the same address in another file": {b"cyd/NOTICE": notice.encode(), b"docs/LICENSE-copy": (line + "\n").encode()},
        "a changed line": {b"cyd/NOTICE": notice.replace(line, line + " ").encode()},
        "the line with a second address": {b"cyd/NOTICE": notice.replace(line, line + " " + stranger).encode()},
    }
    for n, (name, files) in enumerate(cases.items()):
        sub = tmp_path / f"c{n}"
        sub.mkdir()
        rc, doc, out = _real_run(sub, files)
        assert rc != 0 and doc["findings"], (name, out)
