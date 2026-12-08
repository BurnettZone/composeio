#!/usr/bin/env python3
"""Negative control of the leak check: plant what each gate must catch, and fail when a gate stays quiet.

    negative_control.py --private-dir DIR     # the real vocabulary (the merge queue's self-hosted job)
    negative_control.py --synthetic           # a throwaway vocabulary of made-up rules (hosted CI: proves the mechanism only)
    [--no-gitleaks]                           # skip the two gitleaks cases, announced (never the default)
        exit 0 every case gave its expected verdict; 1 a case did not (a gate stopped firing, or fired on clean input); 2 could not run

The cases are the rows of fixtures/cases.tsv. The rows named `...-each-...` are the cases of `leakcheck.py commits`: what ONE commit
of a range publishes even when a later commit takes it back, and what makes that scan refuse. A row the runner does not implement, or a case it implements that the table does
not name, is a failure: the table and the runner cannot drift apart silently.

Why this exists: a green leak check means "none of these N patterns appeared". If a rule, the diff builder, the commit-message
scan or the PUBLISH-EXCLUDE refusal stops working, the check stays green on real PRs and looks exactly like a clean one. This
run turns that into a red queue build. The planted strings are each rule's OWN control (read from the vocabulary at run time),
so nothing private is written into this repository, and the scratch repositories live under the system temp folder.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pathlib
import re
import secrets
import string
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parents[1]
TOOLS = REPO / "tools"
CASES = HERE / "fixtures" / "cases.tsv"
NOREPLY_DOMAIN = "users.noreply." + "github.com"          # in parts: no file holds an address that a rule would find
OWN_ADDRESS = "negative-control@" + NOREPLY_DOMAIN     # the one address that every commit of the control is written with: only a noreply address passes
SYNTHETIC_VOCAB = (
    "# synthetic vocabulary for the hosted negative control: made-up terms, no real ones\n"
    "\\bexample-private-host\\.invalid\\b\texample-private-host.invalid\tsynthetic private host\tsynthetic-host\n"
    "(?i)/srv/example-private-share\\b\t/srv/example-private-share/x\tsynthetic private path\tsynthetic-path\n"
    "^compose_projects/example-withheld/[^\\s#]+$\tcompose_projects/example-withheld/x.py\tsynthetic path-anchored rule\tsynthetic-path-anchored\n"
)
SYNTHETIC_DENY = "# synthetic denylist\n(?i)\\bexample corp\\b\tExample Corp\tsynthetic organisation\tsynthetic-org\n"


def load_guard():
    spec = importlib.util.spec_from_file_location("_composeio_disclosure_guard", TOOLS / "disclosure_guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_leakcheck():
    spec = importlib.util.spec_from_file_location("_composeio_leakcheck", TOOLS / "leakcheck.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def rules_of(guard, pdir):
    """-> [(name, control)] for every rule the gate will load: the guard's builtins, the public structural rules, then both private files."""
    out = [(r.name, r.control) for r in guard.BUILTIN_RULES]
    out += [(name, control) for _pattern, control, _why, name in load_leakcheck().public_rules()]
    for fn in ("publish-vocabulary.tsv", "disclosure-denylist.tsv"):
        p = pdir / fn
        if not p.is_file():
            raise SystemExit(f"[negative-control] COULD NOT RUN: {fn} is missing from the private dir")
        rules, problems, _rows = guard._parse_rows(p, p.read_text(encoding="utf-8"))
        if problems:
            raise SystemExit(f"[negative-control] COULD NOT RUN: {fn} has {len(problems)} refused row(s); run the guard's --selftest")
        out += [(r.name, r.control) for r in rules]
    return out


def sh(cwd, *args, env=None):
    return subprocess.run(list(args), cwd=cwd, capture_output=True, text=True, env=env)


def g(repo, *args):
    p = sh(repo, "git", *args)
    if p.returncode != 0:
        raise SystemExit(f"[negative-control] COULD NOT RUN: git {' '.join(args)}: {p.stderr.strip()}")
    return p.stdout.strip()


def commit(repo, files, message, remove=()):
    for rel, text in files.items():
        f = repo / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
        g(repo, "add", rel)
    for rel in remove:
        g(repo, "rm", "-q", rel)
    g(repo, "-c", "user.name=negative-control", "-c", "user.email=" + OWN_ADDRESS,
      "commit", "-q", "--no-verify", "-m", message)
    return g(repo, "rev-parse", "HEAD")


def new_repo(root, name):
    repo = root / name
    repo.mkdir()
    g(repo, "init", "-q", "-b", "main")
    base = commit(repo, {"README.md": "scratch repository of the leak-check negative control\n",
                         "PUBLISH-EXCLUDE": "held/   # the negative control's excluded prefix\n"}, "base")
    return repo, base


def leakcheck(repo, base, pdir, work, tag, **how):
    pr_text = how.get("pr_text")
    report = work / f"{tag}.json"
    cmd = [sys.executable, "-I", str(TOOLS / "leakcheck.py"), "diff", "--repo", str(repo), "--base", base,
           "--private-dir", str(pdir), "--report", str(report)]
    if pr_text is not None:
        t = work / f"{tag}-pr.txt"
        t.write_text(pr_text, encoding="utf-8")
        cmd += ["--pr-text", str(t)]
    p = sh(REPO, *cmd)
    try:
        doc = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = {"result": "no-report", "findings": []}
    return p.returncode, doc.get("result"), doc.get("findings", []), p.stdout


def each_commit(repo, base, pdir, work, tag, **how):
    """leakcheck.py commits over base..head (how: head, default HEAD) -> (exit code, result, findings each with its `commit`,
    everything printed, the report)."""
    head = how.get("head", "HEAD")
    report = work / f"{tag}.json"
    p = sh(REPO, sys.executable, "-I", str(TOOLS / "leakcheck.py"), "commits", "--repo", str(repo), "--base", base, "--head", head,
           "--private-dir", str(pdir), "--report", str(report))
    try:
        doc = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = {"result": "no-report", "commits": []}
    findings = [dict(f, commit=c["commit"]) for c in doc.get("commits", []) for f in c.get("findings", [])]
    return p.returncode, doc.get("result"), findings, p.stdout + p.stderr, doc


def commit_as(repo, files, message, **how):
    """commit() with a chosen author and committer (how: author, committer, each (name, address); remove, paths to remove);
    the default is the negative control's own."""
    author, committer, remove = how.get("author"), how.get("committer"), how.get("remove", ())
    for rel, data in files.items():
        f = repo / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        g(repo, "add", "--", rel)
    for rel in remove:
        g(repo, "rm", "-q", "--", rel)
    env = dict(os.environ)
    own = ("negative-control", OWN_ADDRESS)
    for role, who in (("AUTHOR", author or own), ("COMMITTER", committer or own)):
        env[f"GIT_{role}_NAME"], env[f"GIT_{role}_EMAIL"] = who
    p = sh(repo, "git", "commit", "-q", "--no-verify", "--allow-empty", "-m", message, env=env)
    if p.returncode != 0:
        raise SystemExit(f"[negative-control] COULD NOT RUN: git commit: {p.stderr.strip()}")
    return g(repo, "rev-parse", "HEAD")


def planted_in(guard, pdir, shapes, unsafe):
    """-> (text, the rule's control) for the first private rule whose control, written into one of `shapes` (format strings
    with one {}), still matches its own rule and holds none of the `unsafe` characters; (None, None) when no rule can be."""
    builtin = {r.name for r in guard.BUILTIN_RULES}
    by_name = {}
    for fn in ("publish-vocabulary.tsv", "disclosure-denylist.tsv"):
        loaded, _problems, _rows = guard._parse_rows(pdir / fn, (pdir / fn).read_text(encoding="utf-8"))
        for r in loaded:
            by_name.setdefault(r.name, r)
    for name, r in by_name.items():
        if name in builtin or any(ch in r.control for ch in unsafe):
            continue
        for shape in shapes:
            text = shape.format(r.control)
            if r.rx.search(text):
                return text, r.control
    return None, None


def many_commits(repo, base, count):
    """-> the head of `count` empty commits on top of `base`, written by one `git fast-import` (a commit each would take seconds)."""
    stream = "".join(
        f"commit refs/heads/many\nmark :{i}\ncommitter negative-control <{OWN_ADDRESS}> {1700000000 + i} +0000\n"
        f"data 6\nclean\n\nfrom {base if i == 1 else ':' + str(i - 1)}\n\n" for i in range(1, count + 1))
    p = subprocess.run(["git", "fast-import", "--quiet"], cwd=repo, input=stream, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit(f"[negative-control] COULD NOT RUN: git fast-import: {p.stderr.strip()}")
    return g(repo, "rev-parse", "refs/heads/many")


def cleanup(repo, base, scope):
    p = sh(REPO, sys.executable, "-I", str(TOOLS / "cleanup_check.py"), "--repo", str(repo), "--base", base, "--scope", *scope)
    return p.returncode, p.stdout


def fake_key():
    alphabet = string.ascii_letters + string.digits
    return "sk-ant-api03-" + "".join(secrets.choice(alphabet) for _ in range(93)) + "AA"


def gitleaks(repo, base, history):
    cmd = [sys.executable, "-I", str(TOOLS / "ci_gitleaks.py"), "--tree", str(repo)]
    if history:
        cmd += ["--history-base", base, "--require-history"]
    env = dict(os.environ)
    env.pop("BASE_REF", None)
    p = sh(REPO, *cmd, env=env)
    return p.returncode, p.stdout


WORK_PREFIX = "leakcheck-negctl-"


def load_workdir():
    """tools/workdir.py, loaded by path (from the repository's tools/ folder; the gates run under `python -I`, so it is not on sys.path)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("_composeio_workdir", TOOLS / "workdir.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main(argv=None):
    ap = argparse.ArgumentParser()
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--private-dir")
    src.add_argument("--synthetic", action="store_true")
    ap.add_argument("--no-gitleaks", action="store_true")
    a = ap.parse_args(argv)

    listed = [ln.split("\t")[0] for ln in CASES.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")]
    # The work folder holds the scratch repositories and, with --synthetic, the throwaway vocabulary: tools/workdir.py removes it
    # on every exit unless COMPOSEIO_KEEP_WORK=1 (it used to be left in TMPDIR on every run).
    return load_workdir().run_in_work_dir(WORK_PREFIX, "negative-control", lambda w: _control(a, listed, pathlib.Path(w)))


class Ctx:
    """What every case of `leakcheck.py commits` needs: the guard's loader, the vocabulary, a planted string, and where results go."""

    def __init__(self, case, guard, pdir, work):
        self.case, self.guard, self.pdir, self.work = case, guard, pdir, work
        self.probe = self.empty = self.clean = self.cbase = None

    def red_at(self, cid, where, at, **how):
        """Red, every finding at commit `want` and one of them at `where`, against `parents` different parents; nothing printed
        holds the planted string; and (unless net_green is False) the scan of the net difference of the same range is green."""
        repo, base, want = at
        term = how.get("term") or self.probe
        rc, res, f, out, _doc = each_commit(repo, base, self.pdir, self.work, cid)
        hit = [x for x in f if x["commit"] == want and where in x["where"]]
        against = len({x["parent"] for x in hit})
        ok = rc == 1 and res == "red" and hit and against == how.get("parents", 1) and all(x["commit"] == want for x in f) and term not in out
        detail = f"exit {rc}, {res}, {len(hit)} finding(s) at the planted commit ({where}) against {against} parent(s), {len(f) - len(hit)} elsewhere"
        if term in out:
            detail += "; THE PLANTED STRING WAS PRINTED"
        if how.get("net_green", True):
            nrc, nres, _nf, _nout = leakcheck(repo, base, self.pdir, self.work, cid + "-net")
            ok = ok and nrc == 0 and nres == "green"
            detail += f"; net difference: exit {nrc}, {nres}"
        self.case(cid, bool(ok), detail)

    def refused(self, cid, at, must_say, private=None):
        repo, base, head = at
        rc, res, _f, out, _doc = each_commit(repo, base, private or self.pdir, self.work, cid, head=head)
        self.case(cid, rc == 1 and res == "refused" and "REFUSED" in out and must_say in out and "GREEN" not in out,
                  f"exit {rc}, {res}" + ("" if must_say in out else f"; the refusal does not say {must_say!r}"))

    def transient(self, cid, name, data, where, **how):
        """One commit adds file `name` holding `data`, the next removes it: red at the first commit, at `where`."""
        repo, base = new_repo(self.work, cid)
        want = commit_as(repo, {name: data}, "add a file")
        commit_as(repo, {}, "remove the file", remove=[name])
        self.red_at(cid, where, (repo, base, want), **how)


def _text_cases(ctx):
    probe = ctx.probe
    repo, base = new_repo(ctx.work, "each-term")
    want = commit(repo, {"notes.txt": f"a line naming {probe}\n"}, "add notes")
    commit(repo, {"notes.txt": "a clean line\n"}, "reword notes")
    ctx.red_at("red-each-transient-term", "notes.txt:1", (repo, base, want))

    repo, base = new_repo(ctx.work, "each-message")
    want = commit(repo, {"notes.txt": "a clean line\n"}, f"a message that names {probe}")
    commit(repo, {"notes.txt": "another clean line\n"}, "a clean message")
    ctx.red_at("red-each-message", "message", (repo, base, want), net_green=False)

    ctx.transient("red-each-binary", "blob.bin", b"\x00\x01\x02\n" + probe.encode("utf-8") + b"\n\x00\xff", "blob.bin")

    repo, base = new_repo(ctx.work, "each-renamed")
    want = commit(repo, {"notes/old.txt": f"line one\na line naming {probe}\nline three\n"}, "add notes")
    g(repo, "mv", "notes/old.txt", "notes/new.txt")
    commit(repo, {"notes/new.txt": "line one\na clean line\nline three\n"}, "rename and reword the notes")
    ctx.red_at("red-each-renamed-away", "notes/old.txt:2", (repo, base, want))


def _identity_case(ctx):
    name, name_term = planted_in(ctx.guard, ctx.pdir, ("zz {} zz", "{}"), "<>\n\r\0")
    if name is None:
        ctx.case("red-each-identity", False, "no rule's control can be written into an author or committer field")
        return
    addressed = name + "@" + NOREPLY_DOMAIN      # an address that passes the noreply rule: only the term scan can turn it red
    repo, base = new_repo(ctx.work, "each-identity")
    clean_id = ("negative-control", OWN_ADDRESS)
    plants = [("author name", dict(author=(name, clean_id[1]))), ("author address", dict(author=(clean_id[0], addressed))),
              ("committer name", dict(committer=(name, clean_id[1]))), ("committer address", dict(committer=(clean_id[0], addressed)))]
    shas = {label: commit_as(repo, {f"f{i}.txt": "a clean line\n"}, "a clean message", **who) for i, (label, who) in enumerate(plants)}
    rc, res, f, out, _doc = each_commit(repo, base, ctx.pdir, ctx.work, "red-each-identity")
    got = {label: [x for x in f if x["commit"] == sha and x["where"].startswith(label)] for label, sha in shas.items()}
    # the name and the address are also read as one line (a term may be split over them): that finding belongs to the same field
    stray = [x for x in f if not any(x["commit"] == sha and x["where"].startswith(label.split()[0]) for label, sha in shas.items())]
    ctx.case("red-each-identity", rc == 1 and res == "red" and all(got.values()) and not stray and name_term not in out,
             f"exit {rc}, {res}, fields found {sum(1 for v in got.values() if v)}/4, {len(stray)} stray finding(s) {sorted({x['where'] for x in stray})}"
             + ("; THE PLANTED STRING WAS PRINTED" if name_term in out else ""))


def _noreply_case(ctx):
    """An author address and a committer address outside the noreply domain, each in a commit of its own, are red at that commit with the rule
    `identity-not-noreply` and print nothing of the address; the clean commit after them is not. Removing the rule turns this case red."""
    outside = "@".join(("someone", "outside-company.example"))
    lookalike = OWN_ADDRESS + ".example.org"
    repo, base = new_repo(ctx.work, "each-not-noreply")
    own = ("negative-control", OWN_ADDRESS)
    shas = {"author": commit_as(repo, {"a.txt": "a clean line\n"}, "a clean message", author=("x", outside)),
            "committer": commit_as(repo, {"b.txt": "a clean line\n"}, "a clean message", committer=("x", lookalike)),
            "none": commit_as(repo, {"c.txt": "a clean line\n"}, "a clean message", author=own, committer=own)}
    rc, res, f, out, _doc = each_commit(repo, base, ctx.pdir, ctx.work, "red-each-not-noreply")
    got = {k: [x for x in f if x["commit"] == sha and x["rule"] == "identity-not-noreply" and x["where"].startswith(k)] for k, sha in shas.items()}
    shown = any(part in out for part in ("outside-company", "someone", "example.org"))
    ctx.case("red-each-not-noreply", rc == 1 and res == "red" and len(got["author"]) == 1 and len(got["committer"]) == 1 and not got["none"] and len(f) == 2 and not shown,
             f"exit {rc}, {res}, author {len(got['author'])}, committer {len(got['committer'])}, clean commit {len(got['none'])}, {len(f)} finding(s)"
             + ("; THE ADDRESS WAS PRINTED" if shown else ""))


def _noreply_variants_case(ctx):
    """Seven commits whose author or committer is an outside address in a different way (a plain one, a suffix after the noreply domain, a prefix
    before it, a second @, GitHub's merge committer on a commit with one parent, a name that holds an address in angle brackets, an upper-case
    noreply domain): each of the first six is red with exactly one identity finding (other rules may add theirs: a vocabulary can match the text of a commit),
    the last has none (an address is the same with its case changed). A rule that is weakened, not removed, turns this red."""
    outside = "@".join(("someone", "outside-company.example"))
    github = "@".join(("noreply", "github.com"))
    repo, base = new_repo(ctx.work, "each-not-noreply-variants")

    def plain(n, **how):
        return commit_as(repo, {f"v{n}.txt": "a clean line\n"}, "a clean message", **how)

    shas = {"plain": plain(1, author=("x", outside)),
            "suffix": plain(2, committer=("x", OWN_ADDRESS + ".example.org")),
            "prefix": plain(3, author=("x", "negative-control@x" + NOREPLY_DOMAIN)),
            "second at": plain(4, author=("x", "@".join(("someone", "outside-company.example", NOREPLY_DOMAIN)))),
            "github on one parent": plain(5, committer=("GitHub", github)),
            "upper case": plain(7, author=("x", OWN_ADDRESS.upper()))}
    smuggled = raw_commit(repo, g(repo, "rev-parse", "HEAD"), committer=f"a<{outside}> <{OWN_ADDRESS}> 1700000000 +0000")
    shas["brackets in the name"] = smuggled
    rc, res, f, out, _doc = each_commit(repo, base, ctx.pdir, ctx.work, "red-each-not-noreply-variants", head=smuggled)
    # only the identity rules' findings (not-noreply, malformed): a vocabulary may also match the text of such a commit (GitHub's address, a name), and the
    # public email rule may match a header that holds a lookalike address; each is its own finding
    counts = {k: sum(1 for x in f if x["commit"] == sha and x["rule"] in ("identity-not-noreply", "identity-malformed")) for k, sha in shas.items()}
    want = {k: (0 if k == "upper case" else 1) for k in shas}
    shown = any(part in out for part in ("outside-company", "someone", "example.org"))
    ctx.case("red-each-not-noreply-variants", rc == 1 and res == "red" and counts == want and not shown,
             f"exit {rc}, {res}, findings by commit {counts}" + ("; THE ADDRESS WAS PRINTED" if shown else ""))


def _name_and_merge_cases(ctx):
    path, path_term = planted_in(ctx.guard, ctx.pdir, ("planted/{}.txt", "planted/x{}", "{}"), "\"\\\n\r\t\0")
    if path is None or path.startswith("/") or ".." in path.split("/") or "" in path.split("/"):
        ctx.case("red-each-file-name", False, "no rule's control can be written as a file name")
    else:
        repo, base = new_repo(ctx.work, "each-name")
        want = commit_as(repo, {path: "a clean line\n"}, "add a file")
        g(repo, "mv", "--", path, "renamed.txt")
        commit_as(repo, {}, "rename the file")
        ctx.red_at("red-each-file-name", ":0", (repo, base, want), term=path_term)

    repo, base = new_repo(ctx.work, "each-merge")
    g(repo, "checkout", "-q", "-b", "left")
    commit(repo, {"left.txt": "a clean line\n"}, "left side")
    g(repo, "checkout", "-q", "-b", "right", base)
    commit(repo, {"right.txt": "a clean line\n"}, "right side")
    g(repo, "checkout", "-q", "left")
    g(repo, "-c", "user.name=negative-control", "-c", "user.email=" + OWN_ADDRESS, "merge", "-q", "--no-ff", "--no-commit", "right")
    want = commit(repo, {"left.txt": f"a line naming {ctx.probe}, written while merging\n"}, "merge right into left")
    commit(repo, {"left.txt": "a clean line\n"}, "reword the left side")
    ctx.red_at("red-each-merge-resolution", "left.txt:1", (repo, base, want), parents=2)


def _refusal_cases(ctx):
    repo, base = new_repo(ctx.work, "each-ten")
    for i in range(10):
        commit(repo, {f"src/m{i}.py": f"VALUE = {i}\n"}, f"add module {i}")
    rc, res, f, _out, doc = each_commit(repo, base, ctx.pdir, ctx.work, "green-each-ten-commits")
    n = len(doc.get("commits", []))
    ctx.case("green-each-ten-commits", rc == 0 and res == "green" and not f and n == 10 and doc.get("commits_in_range") == 10,
             f"exit {rc}, {res}, {len(f)} finding(s), {n} commit(s) scanned")

    rc, res, f, out, _doc = each_commit(ctx.clean, ctx.cbase, ctx.empty, ctx.work, "refused-each-no-vocabulary")
    ctx.case("refused-each-no-vocabulary", rc == 1 and res == "refused" and "GREEN" not in out, f"exit {rc}, {res}")
    ctx.refused("refused-each-empty-range", (ctx.clean, ctx.cbase, ctx.cbase), "no commit")

    repo, base = new_repo(ctx.work, "each-deep")
    commit(repo, {"a.txt": "a clean line\n"}, "one")
    commit(repo, {"b.txt": "a clean line\n"}, "two")
    shallow = ctx.work / "each-shallow"
    p = sh(ctx.work, "git", "clone", "-q", "--depth", "2", repo.resolve().as_uri(), str(shallow))
    if p.returncode != 0:
        raise SystemExit(f"[negative-control] COULD NOT RUN: git clone --depth: {p.stderr.strip()}")
    ctx.refused("refused-each-shallow", (shallow, g(shallow, "rev-parse", "HEAD~1"), "HEAD"), "shallow")

    repo, base = new_repo(ctx.work, "each-many")
    ctx.refused("refused-each-too-many", (repo, base, many_commits(repo, base, 201)), "more than 200")

    repo, base = new_repo(ctx.work, "each-unreadable")
    ctx.refused("refused-each-unknown-parent", (repo, base, raw_commit(repo, "1" * len(base))), "cannot be")


def raw_commit(repo, parent, extra="", message="a clean message\n", committer=None):
    """-> the id of a commit object written as given (the tree of HEAD): a parent that may not exist, header lines of its own."""
    who = f"negative-control <{OWN_ADDRESS}> 1700000000 +0000"
    raw = (f"tree {g(repo, 'rev-parse', 'HEAD^{tree}')}\n" + "".join(f"parent {p}\n" for p in parent.split())
           + f"author {who}\ncommitter {committer or who}\n{extra}\n{message}")
    p = subprocess.run(["git", "hash-object", "-t", "commit", "-w", "--stdin", "--literally"], cwd=repo, input=raw.encode("utf-8"), capture_output=True)
    if p.returncode != 0:
        raise SystemExit(f"[negative-control] COULD NOT RUN: git hash-object: {p.stderr.decode(errors='replace').strip()}")
    return p.stdout.decode("ascii").strip()


def _zip_of(data):
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("inside.txt", data)
    return buf.getvalue()


def _png_of(data):
    """A PNG whose only text is one compressed international text chunk (iTXt) holding `data`."""
    import struct
    import zlib

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", b"\0\0\0\1\0\0\0\1\x08\0\0\0\0")
            + chunk(b"iTXt", b"Comment\0\x01\0\0\0" + zlib.compress(data)) + chunk(b"IEND", b""))


def _place_cases(ctx):
    """One case for each KIND OF PLACE that a commit publishes and that is not plain UTF-8 text in a plainly named file."""
    import bz2
    import gzip
    import lzma
    line = ctx.probe.encode("utf-8") + b"\n"
    ctx.transient("red-place-name-with-a-space", "release notes.txt", line, "release notes.txt:1")
    ctx.transient("red-place-after-a-form-feed", "page.txt", b"a clean line\x0c" + line, "page.txt:2")
    ctx.transient("red-place-utf16", "wide.txt", ("a clean line\n" + ctx.probe + "\n").encode("utf-16"), "wide.txt:2 (as utf-16")
    ctx.transient("red-place-zip", "packed.zip", _zip_of(line * 20), "zip member 1")
    ctx.transient("red-place-gzip", "packed.gz", gzip.compress(line * 20), "gzip content")
    ctx.transient("red-place-bzip2", "packed.bz2", bz2.compress(line * 20), "bzip2 content")
    ctx.transient("red-place-xz", "packed.xz", lzma.compress(line * 20), "xz content")
    ctx.transient("red-place-png-text", "picture.png", _png_of(line * 5), "PNG text chunk 1")

    repo, base = new_repo(ctx.work, "place-link")
    os.symlink("target naming " + ctx.probe, repo / "link")
    g(repo, "add", "link")
    want = commit_as(repo, {}, "add a link")
    commit_as(repo, {}, "remove the link", remove=["link"])
    ctx.red_at("red-place-link-target", "link:1", (repo, base, want))

    for cid, extra, where in (("red-place-header", f"x-note {ctx.probe}\n", "a header"),
                              ("red-place-merged-tag", f"mergetag object {'1' * 40}\n type commit\n tag v1\n \n {ctx.probe}\n", "mergetag")):
        repo, base = new_repo(ctx.work, cid)
        want = raw_commit(repo, base, extra=extra)
        g(repo, "reset", "-q", "--soft", want)
        ctx.red_at(cid, where, (repo, base, want), net_green=False)

    repo, base = new_repo(ctx.work, "place-block")
    want = commit(repo, {"notes.txt": "a clean line\n"}, f"a clean subject\n\n-----BEGIN NOTE-----\n= {ctx.probe}\n-----END NOTE-----")
    ctx.red_at("red-place-block-in-a-message", "message", (repo, base, want), net_green=False)

    repo, base = new_repo(ctx.work, "place-tag")
    want = commit(repo, {"notes.txt": "a clean line\n"}, "a clean message")
    g(repo, "-c", "user.name=negative-control", "-c", "user.email=" + OWN_ADDRESS, "tag", "-a", "-m", f"a tag that names {ctx.probe}", "v1")
    rc, res, f, out, doc = each_commit(repo, base, ctx.pdir, ctx.work, "red-place-tag")
    hit = [x for x in doc.get("findings", []) if x["where"].startswith("tag ")]
    ctx.case("red-place-tag", rc == 1 and res == "red" and hit and not f and ctx.probe not in out, f"exit {rc}, {res}, {len(hit)} finding(s) in the tag object")


def _split_cases(ctx):
    """A term that no single line holds: two words over a line end, and a term with an invisible character inside it. A
    vocabulary with no rule that can be planted so is said to be so (n/a): the case then proves nothing and is not a failure."""
    term = next((r.control for r in _private_rules(ctx.guard, ctx.pdir) if re.fullmatch(r"\w+( \w+)+", r.control)), None)
    if term is None:
        ctx.case("red-place-wrapped-line", None, "n/a: no rule's control is several plain words")
    else:
        first, _space, rest = term.partition(" ")
        text = f"a line that ends with {first}\n# {rest} and goes on\n"
        ctx.transient("red-place-wrapped-line", "wrapped.txt", text.encode("utf-8"), "wrapped.txt:1 (joined with the next line)", term=term)
    probe = ctx.probe
    hidden = probe[:1] + "\u200b" + probe[1:]
    if len(probe) < 2 or any(r.rx.search(hidden) for r in _private_rules(ctx.guard, ctx.pdir)):
        ctx.case("red-place-invisible-character", None, "n/a: the planted string is too short, or a rule matches through the character")
    else:
        ctx.transient("red-place-invisible-character", "hidden.txt", (hidden + "\n").encode("utf-8"), "hidden.txt:1 (in another form)")


def _private_rules(guard, pdir):
    out = []
    for fn in ("publish-vocabulary.tsv", "disclosure-denylist.tsv"):
        out += guard._parse_rows(pdir / fn, (pdir / fn).read_text(encoding="utf-8"))[0]
    return out


def _unreadable_cases(ctx):
    """What cannot be read is refused, never passed: an unknown format, packed content that is damaged, a name that climbs out."""
    import gzip
    for cid, name, data, must_say in (("refused-place-unknown-format", "data.bin", b"\0\1\2\3 clean \xff\xfe", "zero byte"),
                                      ("refused-place-damaged-archive", "cut.gz", gzip.compress(b"clean " * 400)[:-20], "ends before"),
                                      ("refused-place-bytes-after-packed-content", "two.gz", gzip.compress(b"clean") + b"PK", "after the end")):
        repo, base = new_repo(ctx.work, cid)
        commit_as(repo, {name: data}, "add a file")
        ctx.refused(cid, (repo, base, "HEAD"), must_say)

    repo, base = new_repo(ctx.work, "refused-empty-folder")
    nothing = subprocess.run(["git", "mktree"], cwd=repo, input=b"", capture_output=True).stdout.decode().strip()
    rows = g(repo, "ls-tree", "HEAD") + f"\n040000 tree {nothing}\tempty\n"
    tree = subprocess.run(["git", "mktree"], cwd=repo, input=rows.encode(), capture_output=True).stdout.decode().strip()
    who = ("-c", "user.name=negative-control", "-c", "user.email=" + OWN_ADDRESS)
    ctx.refused("refused-place-empty-folder", (repo, base, g(repo, *who, "commit-tree", tree, "-p", base, "-m", "a tree with an empty folder")), "empty folder")

    repo, base = new_repo(ctx.work, "refused-entry")
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=repo, input=b"clean\n", capture_output=True).stdout.decode().strip()
    tree = subprocess.run(["git", "mktree"], cwd=repo, input=f"100644 blob {blob}\t..\n".encode(), capture_output=True).stdout.decode().strip()
    who = f"negative-control <{OWN_ADDRESS}> 1700000000 +0000"
    raw = f"tree {tree}\nparent {base}\nauthor {who}\ncommitter {who}\n\na tree with an entry named two dots\n"
    head = subprocess.run(["git", "hash-object", "-t", "commit", "-w", "--stdin"], cwd=repo, input=raw.encode(), capture_output=True).stdout.decode().strip()
    ctx.refused("refused-place-entry-name", (repo, base, head), "entry named")

    repo, base = new_repo(ctx.work, "merge-committer")
    side = raw_commit(repo, base, message="a side\n")
    github = "GitHub <" + "@".join(("noreply", "github.com")) + ">"
    merge = raw_commit(repo, f"{base} {side}", message="Merge pull request #1\n", committer=f"{github} 1700000000 +0000")
    rc, res, f, _out, _doc = each_commit(repo, base, ctx.pdir, ctx.work, "green-each-merge-committer", head=merge)
    ctx.case("green-each-merge-committer", rc == 0 and res == "green" and not f, f"exit {rc}, {res}, {len(f)} finding(s)")


def _each_commit_cases(case, guard, pdir, *rest):
    """The cases of `leakcheck.py commits`: what ONE commit of a range publishes, even when a later commit takes it back.
    rest: the empty private dir, the planted string, the work folder, and the clean repository with its base."""
    empty, probe, work, clean, cbase = rest
    ctx = Ctx(case, guard, pdir, work)
    ctx.probe, ctx.empty, ctx.clean, ctx.cbase = probe, empty, clean, cbase
    for part in (_text_cases, _identity_case, _noreply_case, _noreply_variants_case, _name_and_merge_cases, _refusal_cases, _place_cases, _split_cases, _unreadable_cases):
        part(ctx)


def _diff_cases(case, guard, pdir, more):
    """The cases of `leakcheck.py diff`: the net difference of a range, its commit messages, the text of the pull request."""
    rules, names, probe, empty, work = more
    repo, base = new_repo(work, "terms")       # red-every-rule and refused-no-vocabulary share one range
    commit(repo, {"planted/controls.txt": "".join(c + "\n" for _n, c in rules)}, "add planted controls")
    rc, res, f, _out = leakcheck(repo, base, pdir, work, "every-rule")
    fired = {x["rule"] for x in f}
    missing = [n for n in names if n not in fired]
    case("red-every-rule", rc == 1 and res == "red" and not missing,
         f"exit {rc}, {res}, {len(f)} finding(s), {len(names) - len(missing)}/{len(names)} rule(s) fired"
         + (f"; MUTE: {missing}" if missing else ""))
    rc, res, f, _out = leakcheck(repo, base, empty, work, "no-vocab")
    case("refused-no-vocabulary", rc == 1 and res == "refused", f"exit {rc}, {res}")

    repo, base = new_repo(work, "message")
    commit(repo, {"notes.txt": "a clean line\n"}, f"a message that names {probe}")
    rc, res, f, _out = leakcheck(repo, base, pdir, work, "message")
    hit = [x for x in f if "commit-messages.txt" in x["where"]]
    case("red-commit-message", rc == 1 and res == "red" and hit, f"exit {rc}, {res}, {len(hit)} finding(s) in a commit message")

    repo, base = new_repo(work, "prtext")
    commit(repo, {"notes.txt": "a clean line\n"}, "a clean message")
    rc, res, f, _out = leakcheck(repo, base, pdir, work, "prtext", pr_text=f"PR title\n\nbody naming {probe}\n")
    hit = [x for x in f if x["where"].startswith("pr-text.txt:")]
    case("red-pr-text", rc == 1 and res == "red" and hit, f"exit {rc}, {res}, {len(hit)} finding(s) in pr-text.txt")

    repo, base = new_repo(work, "typechange")
    commit(repo, {"docs/link": "a clean line\n"}, "add a file")
    base = g(repo, "rev-parse", "HEAD")
    (repo / "docs" / "link").unlink()
    home_rule = next(r for r in guard.BUILTIN_RULES if r.name == "absolute-home-path")
    target = home_rule.rx.search(home_rule.control).group(0) + "checkout"  # built from the guard's own control: no literal path here
    os.symlink(target, repo / "docs" / "link")
    g(repo, "add", "docs/link")
    commit(repo, {}, "replace the file with a link")
    rc, res, f, _out = leakcheck(repo, base, pdir, work, "typechange")
    hit = [x for x in f if "docs/link:" in x["where"]]
    case("red-typechange-symlink", rc == 1 and res == "red" and hit, f"exit {rc}, {res}, {len(hit)} finding(s) at the type-changed path")

    repo, base = new_repo(work, "excluded")
    commit(repo, {"held/clean.txt": "a clean line\n"}, "a clean message")
    rc, res, f, out = leakcheck(repo, base, pdir, work, "excluded")
    hit = [x for x in f if x["rule"] == "publish-exclude-path"]
    case("red-excluded-path", rc == 1 and res == "red" and len(hit) == 1 and "held/clean" not in out,
         f"exit {rc}, {res}, {len(hit)} publish-exclude-path finding(s)" + ("; THE EXCLUDED PATH WAS PRINTED" if "held/clean" in out else ""))


def _cleanup_cases(case, work):
    repo, base = new_repo(work, "cleanup")
    commit(repo, {"src/__pycache__/m.cpython-313.pyc": "x\n", "src/m.py.bak1": "x\n", "python/tests/render/captures/w.png": "x\n",
                  "held/x.txt": "a clean line\n", "other/y.txt": "a clean line\n"}, "a change carrying scratch files")
    rc, out = cleanup(repo, base, ["src/*", "python/*", "held/*"])
    n = sum(1 for ln in out.splitlines() if ln.startswith("  ") and "[" in ln)
    case("red-cleanup", rc == 1 and n == 5, f"exit {rc}, {n} violation(s)")
    repo, base = new_repo(work, "cleanup-ok")
    commit(repo, {"src/m.py": "VALUE = 1\n"}, "a clean change")
    rc, out = cleanup(repo, base, ["src/*"])
    case("green-cleanup", rc == 0, f"exit {rc}")


def _gitleaks_cases(case, results, more):
    skip, work, clean, cbase = more
    if skip:
        print("[negative-control] NOTE: --no-gitleaks: the gitleaks cases were NOT run")
        for cid in ("gitleaks-red-tree", "gitleaks-red-history", "gitleaks-green"):
            results[cid] = (None, "skipped by --no-gitleaks")
        return
    key = fake_key()
    repo, base = new_repo(work, "key-tree")
    commit(repo, {"settings.py": f'API_KEY = "{key}"\n'}, "add settings")
    rc, _out = gitleaks(repo, base, history=False)
    case("gitleaks-red-tree", rc == 1, f"exit {rc}")
    repo, base = new_repo(work, "key-history")
    commit(repo, {"settings.py": f'API_KEY = "{key}"\n'}, "add settings")
    commit(repo, {}, "remove settings", remove=["settings.py"])
    rc, _out = gitleaks(repo, base, history=True)
    case("gitleaks-red-history", rc == 1, f"exit {rc}")
    rc, _out = gitleaks(clean, cbase, history=True)
    case("gitleaks-green", rc == 0, f"exit {rc}")


def _tell(listed, results):
    """Print every case's verdict -> the number of failures. A row the runner does not implement, and a case the table does not
    name, are failures: the table and the runner cannot drift apart silently."""
    bad = 0
    for cid in listed:
        if cid not in results:
            print(f"  FAIL  {cid}: listed in cases.tsv, not implemented by this runner")
            bad += 1
    for cid, (ok, detail) in results.items():
        if cid not in listed:
            print(f"  FAIL  {cid}: implemented here, not listed in cases.tsv")
            bad += 1
        elif ok is None:
            print(f"  SKIP  {cid}: {detail}")
        elif ok:
            print(f"  ok    {cid}: {detail}")
        else:
            print(f"  FAIL  {cid}: {detail}")
            bad += 1
    return bad


def _control(a, listed, work):
    """main()'s body from the work folder on, run inside the folder main() owns."""
    if a.synthetic:
        pdir = work / "private"
        pdir.mkdir()
        (pdir / "publish-vocabulary.tsv").write_text(SYNTHETIC_VOCAB, encoding="utf-8")
        (pdir / "disclosure-denylist.tsv").write_text(SYNTHETIC_DENY, encoding="utf-8")
    else:
        pdir = pathlib.Path(a.private_dir).expanduser().resolve()
    guard = load_guard()
    rules = rules_of(guard, pdir)
    names = sorted({n for n, _c in rules})
    probe = next(c for n, c in rules if n not in {r.name for r in guard.BUILTIN_RULES})
    empty = work / "empty-private"
    empty.mkdir()

    results = {}

    def case(cid, ok, detail):
        results[cid] = (ok, detail)

    _diff_cases(case, guard, pdir, (rules, names, probe, empty, work))
    _cleanup_cases(case, work)
    clean, cbase = new_repo(work, "clean")
    commit(clean, {"app/config.py": 'BROKER = "mqtt-broker.local"  # placeholder; the deployment supplies the real host\n'},
           "config: name the broker by its placeholder")
    rc, res, f, _out = leakcheck(clean, cbase, pdir, work, "clean", pr_text="A clean PR\n\nNothing private here.\n")
    case("green-clean", rc == 0 and res == "green" and not f, f"exit {rc}, {res}, {len(f)} finding(s)")
    _each_commit_cases(case, guard, pdir, empty, probe, work, clean, cbase)
    _gitleaks_cases(case, results, (a.no_gitleaks, work, clean, cbase))
    bad = _tell(listed, results)
    mode = "synthetic vocabulary" if a.synthetic else "private vocabulary"
    print(f"[negative-control] {len(results)} case(s), {bad} failure(s), {len(names)} rule(s) ({mode}); scratch: {work} (removed at exit unless COMPOSEIO_KEEP_WORK=1)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
