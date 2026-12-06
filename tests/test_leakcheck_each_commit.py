"""`tools/leakcheck.py commits`: the leak check reads EVERY commit of a range, not only the range's net difference.

Why: the merge queue lands a pull request with the method MERGE, so every commit of it is published. A private term that one
commit adds and the next removes is not in the net difference, and it is public for good once the commits land.

These tests use the negative control's SYNTHETIC vocabulary (made-up terms). The planted cases themselves are rows of
tests/leakcheck/fixtures/cases.tsv, run by tests/leakcheck/negative_control.py on every pull request; this file runs that
control, pins the refusals that no real repository can stage (a count that disagrees, a parent that is not there, a commit
header that cannot be understood), and pins the wiring: tools/queue_leakcheck.py must run the scan, from its own checkout.
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

NOREPLY = "@".join(("tester", "users.noreply." + "github.com"))      # in parts: no file holds an address that a rule would find

REPO = pathlib.Path(__file__).resolve().parents[1]
TOOLS = REPO / "tools"
NEGATIVE_CONTROL = REPO / "tests" / "leakcheck" / "negative_control.py"
EACH_CASES = ("red-each-transient-term", "red-each-message", "red-each-identity", "red-each-file-name", "red-each-binary",
              "red-each-merge-resolution", "red-each-renamed-away", "green-each-ten-commits", "refused-each-no-vocabulary",
              "refused-each-empty-range", "refused-each-shallow", "refused-each-too-many", "refused-each-unknown-parent",
              "green-each-merge-committer", "red-each-not-noreply", "red-each-not-noreply-variants")
# one case for each KIND OF PLACE that a commit publishes (the negative control runs them on every pull request)
PLACE_CASES = ("red-place-name-with-a-space", "red-place-after-a-form-feed", "red-place-utf16", "red-place-zip", "red-place-gzip",
               "red-place-bzip2", "red-place-xz", "red-place-png-text", "red-place-link-target", "red-place-header", "red-place-merged-tag",
               "red-place-tag", "red-place-block-in-a-message", "red-place-wrapped-line", "red-place-invisible-character", "refused-place-unknown-format",
               "refused-place-damaged-archive", "refused-place-bytes-after-packed-content", "refused-place-empty-folder", "refused-place-entry-name")


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def nc():
    return _load(NEGATIVE_CONTROL, "_negctl_for_each_commit")


@pytest.fixture()
def lc():
    return _load(TOOLS / "leakcheck.py", "_leakcheck_each_commit_under_test")


def clean_env(tmp_path, **extra):
    """An environment in which git reads no configuration of the machine and no hook of this checkout."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "COMPOSEIO_", "FACTLATTICE_"))}
    env.update(HOME=str(home), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", TMPDIR=str(tmp_path),
               GIT_AUTHOR_NAME="tester", GIT_AUTHOR_EMAIL=NOREPLY,
               GIT_COMMITTER_NAME="tester", GIT_COMMITTER_EMAIL=NOREPLY, **extra)
    return env


def git(repo, *args, env):
    p = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=repo, env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


def term_of(nc):
    return nc.SYNTHETIC_VOCAB.splitlines()[1].split("\t")[1]


def private_dir(nc, tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    (private / "publish-vocabulary.tsv").write_text(nc.SYNTHETIC_VOCAB, encoding="utf-8")
    (private / "disclosure-denylist.tsv").write_text(nc.SYNTHETIC_DENY, encoding="utf-8")
    return private


def new_repo(tmp_path, env, lines):
    """-> (repo, base, [sha per line]): a base commit, then one commit per entry of `lines`, each rewriting notes.txt."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main", env=env)
    (repo / "README.md").write_text("scratch\n")
    git(repo, "add", "-A", env=env)
    git(repo, "commit", "-q", "-m", "base", env=env)
    base, shas = git(repo, "rev-parse", "HEAD", env=env), []
    for i, line in enumerate(lines):
        (repo / "notes.txt").write_text(line + "\n")
        git(repo, "add", "-A", env=env)
        git(repo, "commit", "-q", "-m", f"change {i}", env=env)
        shas.append(git(repo, "rev-parse", "HEAD", env=env))
    return repo, base, shas


@pytest.fixture()
def run_commits(lc, nc, tmp_path, monkeypatch, capsys):
    """A function (repo, base) -> (exit code, printed text, report): leakcheck.py commits in process, so that a test can replace
    one of its parts, over the negative control's made-up vocabulary."""
    for k, v in clean_env(tmp_path).items():
        monkeypatch.setenv(k, v)
    private, report = private_dir(nc, tmp_path), tmp_path / "report.json"

    def run(repo, base):
        rc = lc.main(["commits", "--repo", str(repo), "--base", base, "--private-dir", str(private), "--report", str(report)])
        out = capsys.readouterr()
        return rc, out.out + out.err, json.loads(report.read_text(encoding="utf-8")) if report.exists() else {}
    return run


# ---- the planted cases: the negative control, with a synthetic vocabulary ---------------------------------------------------

def test_the_negative_control_runs_every_each_commit_case_and_each_gives_its_verdict(tmp_path):
    r = subprocess.run([sys.executable, "-I", str(NEGATIVE_CONTROL), "--synthetic", "--no-gitleaks"], cwd=tmp_path,
                       env=clean_env(tmp_path), capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout + r.stderr
    for cid in EACH_CASES + PLACE_CASES:
        assert f"  ok    {cid}: " in r.stdout, r.stdout
    assert "FAIL" not in r.stdout
    assert r.stdout.count("  SKIP  ") == 3 and "n/a" not in r.stdout, r.stdout      # the three gitleaks cases, and no case that could not be planted


def test_the_identity_variants_case_counts_only_identity_findings_whatever_the_vocabulary_holds(tmp_path):
    """The runner's private vocabulary has rules that also match the text of some variant commits (GitHub's merge committer on one parent, a
    prefix before the noreply domain), so those commits carry term findings beside the identity finding. The case must count the identity
    rule's findings only, as red-each-not-noreply does. Made-up rules here stand for them; no real term is used."""
    pdir = tmp_path / "private"
    pdir.mkdir()
    host = "\\bexample-private-host\\.invalid\\b\texample-private-host.invalid\tsynthetic host\tsyn-host\n"
    addr = "(?i)\\bnoreply@github\\.com\\b\t" + "@".join(("noreply", "github.com")) + "\tmade-up address rule\tsyn-addr\n"
    name = "(?i)\\bGitHub <\\S+>\tGitHub <q@x.invalid>\tmade-up name rule\tsyn-name\n"
    prefix = "(?i)@xusers\\.\tq@xusers.invalid\tmade-up prefix rule\tsyn-prefix\n"
    (pdir / "publish-vocabulary.tsv").write_text(host + addr + name + prefix, encoding="utf-8")
    (pdir / "disclosure-denylist.tsv").write_text("# made up\n(?i)\\bexample corp\\b\tExample Corp\tsynthetic organisation\tsyn-org\n", encoding="utf-8")
    r = subprocess.run([sys.executable, "-I", str(NEGATIVE_CONTROL), "--private-dir", str(pdir), "--no-gitleaks"], cwd=tmp_path,
                       env=clean_env(tmp_path), capture_output=True, text=True, timeout=300)
    assert "  ok    red-each-not-noreply-variants: " in r.stdout, r.stdout + r.stderr


def test_every_each_commit_case_is_a_row_of_the_table():
    rows = [ln.split("\t")[0] for ln in (REPO / "tests" / "leakcheck" / "fixtures" / "cases.tsv").read_text().splitlines()]
    assert sorted(c for c in rows if "-each-" in c) == sorted(EACH_CASES)
    assert sorted(c for c in rows if "-place-" in c) == sorted(PLACE_CASES)


# ---- a clean pass names what it read ----------------------------------------------------------------------------------------

def test_a_green_scan_reads_every_commit_and_says_how_many(run_commits, tmp_path):
    env = clean_env(tmp_path)
    repo, base, shas = new_repo(tmp_path, env, ["one", "two", "three"])
    rc, out, doc = run_commits(repo, base)
    assert rc == 0, out
    assert doc["result"] == "green" and doc["commits_in_range"] == 3
    assert [c["commit"] for c in doc["commits"]] == shas
    assert "3 of 3 commit(s)" in out and "GREEN" in out


def test_a_term_in_the_first_commit_of_the_history_is_found(run_commits, nc, tmp_path):
    """A commit with no parent (a second history merged in) is scanned whole, against the empty tree."""
    env = clean_env(tmp_path)
    repo, base, _shas = new_repo(tmp_path, env, ["one"])
    git(repo, "checkout", "-q", "--orphan", "other", env=env)
    (repo / "notes.txt").write_text(f"names {term_of(nc)}\n")
    git(repo, "add", "-A", env=env)
    git(repo, "commit", "-q", "-m", "another first commit", env=env)
    root = git(repo, "rev-parse", "HEAD", env=env)
    (repo / "notes.txt").write_text("clean\n")
    git(repo, "add", "-A", env=env)
    git(repo, "commit", "-q", "-m", "reword", env=env)
    rc, out, doc = run_commits(repo, base)
    assert rc == 1 and doc["result"] == "red", out
    hits = [(c["commit"], f["where"]) for c in doc["commits"] for f in c["findings"]]
    assert hits and all(sha == root for sha, _w in hits), hits
    assert term_of(nc) not in out


# ---- the limit (the other refusals are in tests/test_publication_scan.py and tests/test_leakcheck_published_bytes.py) ---------

def _refused(rc, out, doc, must_say):
    assert rc == 1, out
    assert doc.get("result") == "refused", doc
    assert "REFUSED" in out and must_say in out, out
    assert "GREEN" not in out


def test_the_limit_is_200_commits_and_one_more_is_a_refusal(run_commits, lc, tmp_path, monkeypatch):
    assert lc.MAX_COMMITS == 200
    env = clean_env(tmp_path)
    repo, base, _shas = new_repo(tmp_path, env, ["one", "two", "three"])
    monkeypatch.setattr(lc, "MAX_COMMITS", 3)
    rc, out, _doc = run_commits(repo, base)
    assert rc == 0, out
    monkeypatch.setattr(lc, "MAX_COMMITS", 2)
    rc, out, doc = run_commits(repo, base)
    _refused(rc, out, doc, "more than 2")


def test_all_history_reads_every_commit_without_a_limit_and_needs_no_base(lc, nc, tmp_path, monkeypatch, capsys):
    env = clean_env(tmp_path)
    repo, _base, shas = new_repo(tmp_path, env, ["one", f"names {term_of(nc)}", "three"])
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(lc, "MAX_COMMITS", 1)
    report = tmp_path / "all.json"
    rc = lc.main(["commits", "--repo", str(repo), "--all-history", "--private-dir", str(private_dir(nc, tmp_path)), "--report", str(report)])
    out = capsys.readouterr().out
    doc = json.loads(report.read_text())
    assert rc == 1 and doc["result"] == "red" and "4 of 4 commit(s)" in out, out
    assert [c["commit"] for c in doc["commits"] if c["findings"]] == [shas[1]], doc["commits"]
    with pytest.raises(SystemExit):
        lc.main(["commits", "--repo", str(repo)])


def test_a_scan_that_answers_neither_pass_nor_refused_is_a_refusal(run_commits, lc, tmp_path, monkeypatch):
    env = clean_env(tmp_path)
    repo, base, _shas = new_repo(tmp_path, env, ["one"])
    monkeypatch.setattr(lc, "run_scan", lambda cmd, work, limit: lc._refusal("the scan's exit code (0) and its report disagree"))
    rc, out, doc = run_commits(repo, base)
    _refused(rc, out, doc, "the scan")


# ---- the wiring: the queue's script runs the scan -----------------------------------------------------------------------------

@pytest.mark.parametrize("transient", [False, True])
def test_the_queue_script_scans_each_commit_of_the_merge_group(nc, tmp_path, transient):
    """A PR of two commits merged onto main, scanned by tools/queue_leakcheck.py from main's checkout. With `transient` the first
    commit names a term and the second removes it: the net difference is clean and the run must still be red. gitleaks and the
    negative control are stubbed (they have their own tests); the term scans are the real ones."""
    term = term_of(nc)
    env = clean_env(tmp_path)
    private, repo = private_dir(nc, tmp_path), tmp_path / "repo"
    shutil.copytree(TOOLS, repo / "tools", ignore=shutil.ignore_patterns("__pycache__"))
    (repo / "tests" / "leakcheck").mkdir(parents=True)
    for stub in (repo / "tools" / "ci_gitleaks.py", repo / "tests" / "leakcheck" / "negative_control.py"):
        stub.write_text("raise SystemExit(0)\n")
    git(repo, "init", "-q", "-b", "main", env=env)
    git(repo, "add", "-A", env=env)
    git(repo, "commit", "-q", "-m", "main", env=env)
    git(repo, "checkout", "-q", "-b", "change", env=env)
    for text in ((f"names {term}" if transient else "clean"), "clean again"):
        (repo / "notes.txt").write_text(text + "\n")
        git(repo, "add", "notes.txt", env=env)
        git(repo, "commit", "-q", "-m", "a change", env=env)
    first = git(repo, "rev-parse", "change~1", env=env)
    git(repo, "checkout", "-q", "main", env=env)
    tree = git(repo, "rev-parse", "change^{tree}", env=env)
    head = git(repo, "commit-tree", tree, "-p", "main", "-p", "change", "-m", "Merge pull request #7", env=env)
    (tmp_path / "pr.txt").write_text("title\n\nclean\n")
    r = subprocess.run([shutil.which("python3"), "-I", str(repo / "tools" / "queue_leakcheck.py"), "--local-probe", "--head", head, "--pr-text",
                        str(tmp_path / "pr.txt"), "--private-dir", str(private), "--output", str(tmp_path / "out")],
                       cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)
    log = r.stdout + r.stderr
    assert "3 of 3 commit(s)" in log, log                    # the two commits of the PR and the group's merge commit
    assert "ok    leakcheck diff (main's copy): exit 0" in log, log        # the net difference is clean either way
    assert r.returncode == (1 if transient else 0), log
    if transient:
        assert f"commit {first[:12]}" in log and "FAIL  leakcheck commits (main's copy): exit 1" in log, log
    assert term not in log
