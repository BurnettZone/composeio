"""The line exception of the leak check, against the real cyd/NOTICE line.

The real structural rules and the real tools/leakcheck_structural_line_exceptions.tsv against the real cyd/NOTICE line. It needs cyd/NOTICE,
which the branch that brings that file brings; the tests of the mechanism itself, with made-up terms, are in
test_publication_scan_line_exceptions.py.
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



def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()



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
