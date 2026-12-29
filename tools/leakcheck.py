#!/usr/bin/env python3
"""ComposeIO's leak check: a thin caller of the shared publication scan (tools/publication_scan.py) with this project's terms.

    leakcheck.py diff --base REF [--head REF] [--repo DIR] [--pr-text FILE] [--private-dir DIR] [--report FILE] [--neutrality-terms FILE]
    leakcheck.py commits --base REF [--head REF] [--repo DIR] [--private-dir DIR | --structural-only] [--report FILE] [--max-commits N | --all-history]
    leakcheck.py tree [--rev REF] [--repo DIR] [--private-dir DIR] [--report FILE] [--neutrality-terms FILE]
        exit 0 green; 1 red or refused (never a pass); 2 the check could not start (a ref that names no commit)

WHAT IS SHARED AND WHAT IS THIS PROJECT'S. The reading (tools/publication_read.py) and the scanning (tools/publication_scan.py)
are shared code that names no project: what is read, how, and what is refused is written there and in docs/leakcheck/. This
file adds only what is ComposeIO's: where the terms are, PUBLISH-EXCLUDE, the one committer that GitHub writes, the note
about the guard's own file, the neutrality terms, and the wording of the result.

`commits` reads EVERY commit that is reachable from HEAD and not from BASE: the whole commit object, and against each of its
parents every entry it adds or changes, as the whole new file. A merge queue that keeps the commits of a pull request
publishes each of them, so a term that one commit adds and the next removes is public and is in no net difference.
`diff` reads the difference between merge-base(BASE, HEAD) and HEAD as one step (whole new files too), the commit objects of
the commits between them, and the text of the pull request (--pr-text). `tree` reads one revision whole.
No patch is parsed in any mode. A file the change does not touch is not read.

THE TERMS. --private-dir, else $COMPOSEIO_LEAKCHECK_PRIVATE, else `<repo>/private/` (gitignored): `publish-vocabulary.tsv` and
`disclosure-denylist.tsv`, in the format publication_scan.py describes. The structural rules of tools/disclosure_guard.py
(an absolute home path) are added from that file's own list at run time. A missing, empty or broken terms file is a refusal.
`publication-exceptions.tsv` in the private dir, when present, is the exceptions file (exact path, blob id, reason).
Terms and exceptions never come from the tree that is judged: a private dir inside the repository is refused when the revision
under judgement, or the one that is checked out, tracks a path there (a change could bring its own exceptions otherwise).
In CI the vocabulary exists only on the self-hosted runner, so it never reaches a GitHub secret, a hosted runner or a log.

PUBLISH-EXCLUDE IS A REFUSAL HERE, NOT A SKIP. An added or changed path that the PUBLISH-EXCLUDE of the base, of the commit or
of its parent names is a finding of its own, `publish-exclude-path`, and the file itself is read like any other file.

THE COMMITTER THAT GITHUB WRITES (MERGE_COMMITTER below) is not matched on a commit with two or more parents (the merge
commits of GitHub's queue); as an author, with another name, or on a commit with one parent it is matched like any other.

ONLY A NOREPLY ADDRESS MAY AUTHOR OR COMMIT (`identity-not-noreply`). In `commits` and in `diff`, the two modes that judge commits, the author
address and the committer address of every commit judged must be a GitHub noreply address (`<anything>@users.noreply.github.com`,
compared without regard to case, with exactly one @); any other address, an empty one, and one with no @ is a finding of its own, naming the commit and the
header, and printing only the length of the address's domain part, never the address. The one other address that passes is the
committer of MERGE_COMMITTER, on a commit with two or more parents, where the rule above allows it. `tree` judges no commit and is unchanged.
An identity header passes only if its raw line holds exactly one `<` and one `>`, with the address between them and neither in the name
(otherwise the finding is `identity-malformed`: the commit and the header, never the text), and the address that git itself reports for it
(%ae, %ce) must pass as well: a name that holds angle brackets cannot make the rule judge another address than git does.
This rule does not depend on the terms: it holds when the vocabulary lists no address at all.

THE PUBLIC EXCEPTIONS OF THE STRUCTURAL RULES. tools/leakcheck_structural_exceptions.tsv has the format of the private exceptions file (exact path,
blob id, reason, one a line, separated by tabs) and every mode loads it, but it exempts a file's content from the structural rules only
(the rules named structural-*): identities, messages, file names, held paths and every private term still read it. It is keyed by blob, so the
next change of an exempted file reads red again until a person reads the new version and writes its row. There is no exemption by the shape
of a line. The one narrower form is tools/leakcheck_structural_line_exceptions.tsv: exact path, the SHA-256 of ONE exact line and a reason. In that
file, and only in a line with exactly that text, the scan reads the line with no rule (a person has read it and the row names its hash); a run with
--neutrality-terms (off by default) gives the whole file, that line included, to disclosure_guard.py, which reads it too.  The rest of the file is
read in full, so another address in the same file, the same line in another file, or a changed line is still found.

THE GUARD'S OWN FILE. tools/disclosure_guard.py holds the control lines of its structural rules, so a version of it is red
unless the exceptions file names that exact version. A change that touches it always prints that a person must read it.
No other file is exempt, and no file is exempt by its name alone.

NEUTRALITY TERMS ARE OFF UNLESS A RUN ASKS ([CXC-SCL-NEUTRALITY-OFF-UNLESS-ASKED]). `--neutrality-terms FILE` (diff and tree) runs
tools/disclosure_guard.py --publication with --require-neutrality-terms over the objects the scan wrote, so a missing, stale or
unusable file refuses; only that run's `neutrality-...` findings and its NEEDS-EYES count are taken from it. The registry for
the guard's corpus exemption is derived as before: one entry per directory `corpora/<id>/` that holds a `.lts` file at the
merge base (the revision, for `tree`), each stood for by an empty marker with a fresh name. The exemption of an agent id that
equals the stem of an `agents/<stem>.md` file does not apply in these modes (the scan writes no file under its own name).
The environment never turns the rules on: FACTLATTICE_NEUTRALITY_TERMS, FACTLATTICE_NEUTRALITY_CONTEXTS and
FACTLATTICE_CORPUS_CONFIG are removed from the guard's environment.

THE STRUCTURAL RULES ARE PUBLIC, AND EVERY MODE LOADS THEM. tools/leakcheck_structural_rules.tsv holds the shapes (a whole email address, a
private IPv4 address, an absolute Windows home path, credential shapes); the guard's own list adds the Linux and macOS home paths. They name
nobody, so the private vocabulary holds only private terms. `commits --structural-only` loads NO private file (it refuses --private-dir, and
the environment's folder is not read): the pre-push hook runs it, and says on every run that the private-term rules did NOT run.
A change to tools/disclosure_guard.py reads red in that mode: the version that the private exceptions file names is not read there.

TIME. git answers within $COMPOSEIO_LEAKCHECK_GIT_SECONDS (default 120) and the scan ends within
$COMPOSEIO_LEAKCHECK_SCAN_SECONDS (default 600), or the run is refused. The scan also ends when this process does.

KNOWN LIMITS. A lexical tripwire catches only the terms somebody wrote down, in the readings publication_read.py lists.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import unicodedata

HERE = pathlib.Path(__file__).resolve().parent
GUARD = HERE / "disclosure_guard.py"
SCANNER = HERE / "publication_scan.py"
VOCAB, DENY, EXCEPTIONS = "publish-vocabulary.tsv", "disclosure-denylist.tsv", "publication-exceptions.tsv"
PUBLIC_RULES = HERE / "leakcheck_structural_rules.tsv"      # the structural rules (shapes, no term): one source for every mode
PUBLIC_LINE_EXCEPTIONS = HERE / "leakcheck_structural_line_exceptions.tsv"      # exact path, SHA-256 of one exact line, reason: the scan reads that one line with no rule, the private vocabulary included, but a run with --neutrality-terms gives the whole file to disclosure_guard.py; the rest is read in full
PUBLIC_EXCEPTIONS = HERE / "leakcheck_structural_exceptions.tsv"      # exact path, blob id, reason: for the structural rules only, every mode
EXCLUDE = "PUBLISH-EXCLUDE"
EXCLUDE_RULE = "publish-exclude-path"
GUARD_PATH = "tools/disclosure_guard.py"
MERGE_NAME, MERGE_ADDRESS = "GitHub", "@".join(("noreply", "github.com"))      # in parts: an address rule would find it here
MERGE_COMMITTER = f"{MERGE_NAME} <{MERGE_ADDRESS}>"
NOREPLY_DOMAIN = "users.noreply." + "github.com"      # the domain of every address that may author or commit a published commit
IDENTITY_RULE = "identity-not-noreply"
MALFORMED_RULE = "identity-malformed"      # an identity header that is not exactly one name, then one address between one < and one >
IDENTITY_LINE = re.compile(r"(author|committer) ([^<>]*?) ?<([^<>]*)>[^<>]*")      # exactly one < and one >, the address between them
# set by an operator or a runner, never by this tool unless a run asks (see NEUTRALITY TERMS in the module docstring)
AMBIENT_NEUTRALITY_ENV = ("FACTLATTICE_NEUTRALITY_TERMS", "FACTLATTICE_NEUTRALITY_CONTEXTS", "FACTLATTICE_CORPUS_CONFIG")
CONTEXTS_FILE = "neutrality-term-contexts.json"
MARKER_PREFIX = "_shipped-at-base-"      # a marker's full name ends in a fresh random token: see add_shipped_markers
UNSAFE_PATH = re.compile(r'["\\\x00-\x1f\x7f]')
MAX_COMMITS = 200                        # `commits` refuses a longer range unless --max-commits or --all-history says otherwise
SECONDS = {"git": ("COMPOSEIO_LEAKCHECK_GIT_SECONDS", 120), "scan": ("COMPOSEIO_LEAKCHECK_SCAN_SECONDS", 600)}
WORK_PREFIX = "leakcheck-"
STRUCTURAL_NOTE = ("[leakcheck] STRUCTURAL-ONLY: the private-term rules (vocabulary, denylist, exceptions) did NOT run and no private file was read; "
                   "only the public structural rules, identities, messages, file names and held paths were checked: a green is not 'no private term present'")


class CouldNotRun(Exception):
    pass


def _load(name):
    """A sibling module of tools/, loaded by path (the gates run under `python -I`, so tools/ is not on sys.path)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(f"_composeio_{name}", HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_workdir():
    return _load("workdir")


READ = _load("publication_read")


def emit(text=""):
    """Print lines that no workflow takes for a command and that hold no control character."""
    for line in str(text).splitlines() or [""]:
        line = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "?", line)
        print((" " + line) if line.startswith(("::", "##[")) else line, flush=True)


def git(repo, *args):
    """-> git's answer as text, read the way the scan reads (no setting of the machine). Raises CouldNotRun."""
    try:
        return READ.Git(repo).read(*args).decode("utf-8", errors="surrogateescape")
    except READ.Refused as e:
        raise CouldNotRun(str(e)) from None


def rev(repo, ref):
    sha = READ.resolve(READ.Git(repo), ref)
    if sha is None:
        raise CouldNotRun(f"{ref!r} does not resolve to a commit (fetch-depth 0 needed)")
    return sha


def private_dir(repo, given):
    d = given or os.environ.get("COMPOSEIO_LEAKCHECK_PRIVATE") or str(pathlib.Path(repo) / "private")
    return pathlib.Path(d).expanduser().resolve()


def private_in_tree(a, repo, pdir, revision):
    """-> the reason why the private dir may not be used: it lies inside the repository, and the revision under judgement or the one
    that is checked out tracks it, something in it, or a folder or link above it. None when that is not so."""
    given = a.private_dir or os.environ.get("COMPOSEIO_LEAKCHECK_PRIVATE") or os.path.join(a.repo, "private")
    places = [(pathlib.Path(a.repo), pathlib.Path(given).expanduser()), (pathlib.Path(repo), pdir)]
    inside = {os.path.relpath(os.path.abspath(d), os.path.abspath(root)) for root, d in places}
    inside = {p for p in inside if p != ".." and not p.startswith("../")}
    files = [f"{p}/{f}" for p in inside for f in (VOCAB, DENY, EXCEPTIONS)] if "." in inside else inside
    held = {_folded(os.path.normpath(p)) for p in files}
    g = READ.Git(repo)
    for tree in dict.fromkeys((revision, READ.resolve(g, "HEAD") or revision)):
        for path in READ.listing(g, tree) if held else ():
            path = _folded(path.decode("utf-8", errors="replace"))
            if any(path == p or path.startswith(p + "/") or p.startswith(path + "/") for p in held):
                return (f"the private folder lies inside the repository and {tree[:12]} tracks a path there: terms and exceptions never "
                        "come from the tree that is judged (name a folder outside it with --private-dir)")
    return None


def _folded(path):
    """A path as a file system that does not tell case or composed letters apart compares it."""
    return unicodedata.normalize("NFC", path).casefold()


def seconds(which):
    """-> the time limit `which` ("git" or "scan") in whole seconds. Raises CouldNotRun for a value that is no positive number."""
    name, default = SECONDS[which]
    text = os.environ.get(name, str(default))
    if not text.isdigit() or int(text) < 1:
        raise CouldNotRun(f"{name} must be a whole number of seconds, 1 or more")
    return int(text)


def exclude_entries(repo, revision):
    """-> the PUBLISH-EXCLUDE entries at `revision` (none when the file is absent), as tools/cleanup_check.py asks for them.
    The scan reads the same file itself (publication_scan.held_prefixes); a line `#PENDING ...` is not yet an entry."""
    scan = _load("publication_scan")
    g = scan.READ.Git(repo)
    try:
        ref = scan.READ.listing(g, revision).get(EXCLUDE.encode())
        data = next(scan.READ.objects(g, [ref[1]]))[2] if ref and ref[0] != READ.SUBMODULE_MODE else b""
        return sorted(p.decode("utf-8", errors="replace") for p in scan.held_prefixes(data))
    except scan.Refused as e:
        raise CouldNotRun(str(e)) from None


def excluded(rel, entries):
    return any(rel.startswith(e) if e.endswith("/") else rel == e for e in entries)


def public_rules():
    """-> [(pattern, control, why, name)] of the public structural rules file, each control with its `{u+XX}` tokens turned into the
    character they stand for (the file never holds a whole address or key, so no scan finds one in it). Raises CouldNotRun for a file that
    is missing or whose row is not four fields; the message names the line, never the row."""
    try:
        text = PUBLIC_RULES.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise CouldNotRun(f"the structural rules file {PUBLIC_RULES.name} cannot be read") from None
    rows = []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 4:
            raise CouldNotRun(f"{PUBLIC_RULES.name}: line {n} is not pattern, control, why and name")
        parts[1] = re.sub(r"\{u\+([0-9a-fA-F]{2,6})\}", lambda m: chr(int(m.group(1), 16)), parts[1])
        rows.append(tuple(parts))
    return rows


def structural_terms(work):
    """-> a terms file holding the structural rules: the guard's own (an absolute home path), written from its list at run time, and the
    public rules file's (email addresses, private addresses, credential shapes). Every mode loads it."""
    rows = []
    for r in _load("disclosure_guard").BUILTIN_RULES:
        rows.append("\t".join(re.sub(r"[\t\r\n]+", " ", x) for x in (r.rx.pattern, r.control, r.why, r.name)))
    rows += ["\t".join(row) for row in public_rules()]
    path = pathlib.Path(work) / "structural-terms.tsv"
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


def shipped_corpus_dirs(repo, revision):
    """-> sorted names of the directories `corpora/<name>/` that hold at least one .lts file at `revision` (what already ships)."""
    names = set()
    for path in git(repo, "ls-tree", "-r", "-z", "--name-only", revision, "--", "corpora/").split("\0"):
        parts = path.split("/")
        if len(parts) >= 3 and parts[0] == "corpora" and path.endswith(".lts") and not parts[1].startswith(".") and not UNSAFE_PATH.search(parts[1]):
            names.add(parts[1])
    return sorted(names)


def write_corpus_registry(repo, revision, work):
    """-> the path of a registry file for the guard's corpus exemption: one entry per directory that ships at `revision`.
    Written as <work>/neutrality-registry/private/corpus-config.json, because the guard takes the trunk of a registry to be the folder
    above the `private/` folder that holds it, and each root to lie inside that trunk at the same relative path as in the scanned tree."""
    trunk = pathlib.Path(work) / "neutrality-registry"
    (trunk / "private").mkdir(parents=True, exist_ok=True)
    doc = {name: {"roots": [str(trunk / "corpora" / name)]} for name in shipped_corpus_dirs(repo, revision)}
    path = trunk / "private" / "corpus-config.json"
    path.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return path


def new_marker_name():
    """A marker file name made fresh for one run. The guard is told it (`--exempt-marker`) and does not scan a file of that name, so a marker
    can never be a finding on a path the PR did not change; a file of the PR cannot carry it, as it did not exist when the PR was written."""
    return f"{MARKER_PREFIX}{secrets.token_hex(8)}.lts"


def add_shipped_markers(root, names, marker):
    """diff mode: the scanned tree holds only what the PR adds, and the guard asks it whether a corpus ships. For each shipped
    directory the PR does not touch, write one empty .lts marker named `marker`, so a mention of that corpus is judged against what is public."""
    for name in names:
        d = pathlib.Path(root) / "corpora" / name
        if not any(d.rglob("*.lts")):
            d.mkdir(parents=True, exist_ok=True)
            (d / marker).write_text("", encoding="utf-8")


# ---- the shared scan, as a process of its own with a time limit ---------------------------------------------------------------

def scan_command(a, pdir, work, what):
    """-> the command line of the shared scan for this run. `what` names the range or the tree (its own arguments; the revision
    under judgement is the one after --head or --tree). Raises READ.Refused when the private dir is part of that tree."""
    revision = what[what.index("--tree" if "--tree" in what else "--head") + 1]
    reason = None if structural_only(a) else private_in_tree(a, pathlib.Path(a.repo).resolve(), pdir, revision)
    if reason:
        raise READ.Refused(reason)
    return [sys.executable, "-I", str(SCANNER), "--repo", str(pathlib.Path(a.repo).resolve()), "--work", str(pathlib.Path(work) / "scan"),
            "--report", str(pathlib.Path(work) / "scan-report.json"), "--seconds", str(seconds("git")), *terms_arguments(a, pdir, work),
            "--held-paths-file", EXCLUDE, "--held-paths-rule", EXCLUDE_RULE, "--note-path", GUARD_PATH,
            "--allow-merge-committer", MERGE_COMMITTER, "--end-with-stdin", *what]


def structural_only(a):
    """True when the run asked for the structural rules alone (`commits --structural-only`: no private file is read)."""
    return bool(getattr(a, "structural_only", False))


def terms_arguments(a, pdir, work):
    """-> the scan's terms and exceptions arguments: the private files then the structural rules, or the structural rules alone."""
    structural = ["--terms", str(structural_terms(work)), "--scoped-exceptions", str(PUBLIC_EXCEPTIONS), "--scoped-rule-prefix", "structural-",
                  "--line-exceptions", str(PUBLIC_LINE_EXCEPTIONS)]
    if structural_only(a):
        return structural
    out = ["--terms", str(pdir / VOCAB), "--terms", str(pdir / DENY), *structural]
    if (pdir / EXCEPTIONS).is_file():
        out += ["--exceptions", str(pdir / EXCEPTIONS)]
    return out


def private_state(a, pdir):
    """What the scope line says of the private folder."""
    return "not read (structural-only)" if structural_only(a) else ("present" if pdir.is_dir() else "MISSING")


def identity_passes(header, name, address, parents):
    """True when this author or committer may stand on a published commit: a GitHub noreply address (one @, a local part, the noreply
    domain), or GitHub's own merge committer."""
    parts = address.lower().split("@")
    if len(parts) == 2 and parts[0] and parts[1] == NOREPLY_DOMAIN:
        return True
    return header == "committer" and parents >= 2 and name == MERGE_NAME and address.lower() == MERGE_ADDRESS


def identity_problem(header, m, reported, parents):
    """-> [(rule, place)] for one identity header of a commit object (`m` its match of IDENTITY_LINE, or None) when it may not stand.
    `reported` is the address that git itself reads for that header: both readings must pass."""
    if m is None:
        return [(MALFORMED_RULE, f"{header} header is not one name and one address in angle brackets")]
    name, address = m.group(2), m.group(3)
    bad = [a for a in (address, reported) if not identity_passes(header, name, a, parents)]
    if not bad:
        return []
    size = len(bad[0].rpartition("@")[2]) if "@" in bad[0] else 0
    return [(IDENTITY_RULE, f"{header} address is not a noreply address (its domain part is {size} characters)")]


def identity_findings(raw, parents, reported):
    """-> [(rule, place)] (no address in a place) for the author and committer headers of one commit object that may not stand.
    `reported` maps each header to the address git itself reports for it (%ae, %ce)."""
    seen = {"author": [], "committer": []}
    for line in raw.split("\n\n", 1)[0].split("\n"):
        header = line.split(" ", 1)[0]
        if header in seen:
            seen[header].append(IDENTITY_LINE.fullmatch(line))
    out = []
    for header, matches in seen.items():
        for m in matches or [None]:          # a header that is missing counts as a malformed one
            out += identity_problem(header, m, reported.get(header, ""), parents)
    return out


def git_reported(repo, commit):
    """-> {"author": %ae, "committer": %ce} as git itself reads them (no mailmap)."""
    lines = git(repo, "log", "-1", "--format=%ae%n%ce", commit, "--").removesuffix("\n").split("\n")
    return dict(zip(("author", "committer"), lines)) if len(lines) == 2 else {}


def add_identity_findings(doc, repo):
    """The identity rule over every commit that the scan listed: its findings are added to the commit and to the count."""
    for c in doc["commits"]:
        raw = git(repo, "cat-file", "commit", c["commit"])
        found = [{"parent": "-", "where": w, "rule": r} for r, w in identity_findings(raw, len(c["parents"]), git_reported(repo, c["commit"]))]
        c["findings"] += found
        doc["findings_count"] += len(found)
    return doc


def run_scan(cmd, work, limit):
    """Run the shared scan -> its report (a dict). A scan that does not end in time, writes no report, or whose exit code
    and report disagree is a refusal, never a pass. The scan's standard input is a pipe that only this process holds open: when this
    process ends, in whatever way, the pipe closes and the scan ends too."""
    theirs, ours = os.pipe()
    try:
        p = subprocess.Popen(cmd, stdin=theirs, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    finally:
        os.close(theirs)
    try:
        p.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        return _refusal(f"the scan did not answer within {limit} s")
    finally:
        os.close(ours)
        if p.poll() is None:
            _end_scan(p)
    try:
        doc = json.loads((pathlib.Path(work) / "scan-report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _refusal(f"the scan wrote no report (exit {p.returncode})")
    return _checked(doc, p.returncode, ranged="--tree" not in cmd)


def _scan(a, pdir, work, what):
    """The shared scan for this run -> its report. A private dir that is part of the tree under judgement is a refusal before it."""
    try:
        cmd = scan_command(a, pdir, work, what)
    except READ.Refused as e:
        return dict(_refusal(str(e)), stopped=True)
    doc = run_scan(cmd, work, seconds("scan"))
    return doc if "--tree" in what else add_identity_findings(doc, pathlib.Path(a.repo).resolve())


def _end_scan(p):
    """End a scan whose standard input has just been closed: it ends itself and its git, and is killed when it does not."""
    try:
        p.wait(timeout=2)
    except subprocess.TimeoutExpired:
        READ._kill_group(p)


def _checked(doc, rc, ranged):
    """-> the scan's report, with every key that this tool reads, or the refusal of a report that does not vouch for anything: one
    whose result is not `pass` without saying why, that disagrees with the exit code, or that names less read than was listed."""
    if not isinstance(doc, dict):
        return _refusal("the scan's report is not a report")
    for key, value in _refusal("").items():          # a report with a key missing is read as one without that content
        if key != "result":
            doc.setdefault(key, [] if key == "refusals" else value)
    faults = doc["findings_count"] or doc["refusals"] or doc["findings"] or any(c.get("findings") for c in doc["commits"])
    passed = doc.get("result") == "pass" and not faults
    if passed != (rc == 0) or doc.get("result") not in ("pass", "refused"):
        return _refusal(f"the scan's exit code ({rc}) and its report disagree")
    if not passed and not faults:
        return _refusal("the scan refused and gave no reason")
    if passed and ranged and not doc["read"].get("commits", 0) == len(doc["commits"]) >= 1:
        return _refusal(f"the scan read {doc['read'].get('commits', 0)} commit(s) and listed {len(doc['commits'])}")
    if passed and not ranged and not doc["read"].get("paths"):
        return _refusal("the scan read no file")
    return doc


def _refusal(reason):
    return {"result": "refused", "findings_count": 0, "commits": [], "findings": [], "refusals": [reason], "kinds": {}, "read": {},
            "exceptions_used": [], "scoped_exceptions_used": [], "line_exceptions_used": [], "noted_paths": {}}


# ---- neutrality terms: the guard, over the objects the scan wrote (module docstring) ----------------------------------------------

def run_guard(root, pdir, report, neutrality):
    """tools/disclosure_guard.py --publication over `root` with the neutrality terms REQUIRED -> (exit code, its report).
    `neutrality` is (terms file, contexts file or None, registry file, marker name)."""
    env = dict(os.environ)
    env["FACTLATTICE_PUBLISH_VOCAB"] = str(pdir / VOCAB)
    env["FACTLATTICE_DISCLOSURE_RULES"] = str(pdir / DENY)
    for k in AMBIENT_NEUTRALITY_ENV:      # deliberate: an ambient setting must never turn the rules on (module docstring)
        env.pop(k, None)
    terms, contexts, registry, marker = neutrality
    env["FACTLATTICE_CORPUS_CONFIG"] = str(registry)
    cmd = [sys.executable, "-I", str(GUARD), "--publication", str(root), "--report", str(report), "--neutrality-terms", str(terms),
           "--require-neutrality-terms", "--exempt-marker", marker]
    if contexts:
        cmd += ["--neutrality-contexts", str(contexts)]
    try:
        p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=seconds("scan"))
    except subprocess.TimeoutExpired:
        return 1, {"result": "refused", "findings": [], "refusals": ["the guard did not answer in time"], "_printed": ""}
    try:
        doc = json.loads(pathlib.Path(report).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = {"result": "refused", "exit_code": p.returncode or 1, "findings": [], "refusals": ["no report written"]}
    doc["_printed"] = p.stdout + p.stderr
    return p.returncode, doc


def neutrality_run(a, repo, pdir, work, revision):
    """The guard's neutrality rules over the scan folder -> (findings as {"where", "rule"}, refusals, the guard's report)."""
    raw = pathlib.Path(work) / "scan" / "raw"
    marker = new_marker_name()
    add_shipped_markers(raw, shipped_corpus_dirs(repo, revision), marker)
    contexts = a.neutrality_contexts or (str(pdir / CONTEXTS_FILE) if (pdir / CONTEXTS_FILE).is_file() else None)
    terms = pathlib.Path(a.neutrality_terms).expanduser().resolve()
    rc, doc = run_guard(raw, pdir, pathlib.Path(work) / "guard-report.json", (terms, contexts, write_corpus_registry(repo, revision, work), marker))
    result, found = doc.get("result"), doc.get("findings", [])
    lines = [ln for ln in doc.pop("_printed", "").splitlines() if not re.match(r"\s+(b\d{6}|paths):\d+\s", ln)]
    emit("\n".join(lines))
    if result == "refused" or (result == "green") != (rc == 0) or (result == "red") != bool(found):
        return [], [f"the guard gave no verdict on the neutrality terms (result {result!r}, exit {rc}): its own lines are above"], doc
    labels = json.loads((pathlib.Path(work) / "scan-report.json").read_text(encoding="utf-8")).get("objects", [])
    out = []
    for item in found:
        if item["rule"].startswith("neutrality-"):
            out.append({"where": _guard_place(item, labels), "rule": item["rule"]})
    return out, [], doc


def _guard_place(item, labels):
    """How a finding of the guard over the scan folder names its place: the object behind the numbered file, and the line."""
    name = item["path"].rsplit("/", 1)[-1]
    if name == "paths":
        return f"path #{item['line']}:0"
    m = re.fullmatch(r"b(\d{6})", name)
    if m and 0 < int(m.group(1)) <= len(labels):
        label = labels[int(m.group(1)) - 1]
        return f"{label}:{item['line']}" + (" (commit-messages.txt)" if label.startswith("commit ") else "")
    return f"an object of the scan:{item['line']}"


# ---- the three modes ------------------------------------------------------------------------------------------------------------

def _eyes_note(eyes):
    return f"NEEDS-EYES: {eyes['count']} hit(s) in {eyes['files']} file(s) (not red; listed above, a person looks)"


def _notes(doc):
    """What a person is told beside the verdict: the kinds of content met, the exceptions used, a change to the guard's file."""
    if doc.get("kinds"):
        emit("[leakcheck] kinds read: " + ", ".join(f"{k} {n}" for k, n in sorted(doc["kinds"].items())))
    for used in doc.get("exceptions_used", []):
        emit(f"[leakcheck] exception used (its content was not matched; the exceptions file names this exact version): {used}")
    for used in doc.get("line_exceptions_used", []):
        emit(f"[leakcheck] public line exception in force (no rule reads the one line it names; every other line of the file is read in full): {used}")
    for used in doc.get("scoped_exceptions_used", []):
        emit(f"[leakcheck] public exception used (only the structural rules skipped its content; the exceptions file names this exact version): {used}")
    for path, where in doc.get("noted_paths", {}).items():
        emit(f"[leakcheck] NOTE: {path} is changed by {', '.join(sorted(set(where)))}: a person must read that change "
             "(the scan reads it like any file; its own control lines are findings unless the exceptions file names this version)")


def _verdict(doc, extra_findings=0):
    if doc.get("findings_count", 0) + extra_findings:
        return "red"
    return "green" if doc.get("result") == "pass" and not doc.get("refusals") else "refused"


def _write_report(path, out):
    """-> None, or the sentence of the refusal when the report cannot be written."""
    if not path:
        return None
    try:
        pathlib.Path(path).write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    except OSError as e:
        return f"the report cannot be written ({type(e).__name__})"
    return None


def _check_commits(a, repo, pdir, work):
    """`commits`: main()'s body, run inside the work folder main() owns."""
    try:
        head = rev(repo, a.head)
        base = None if a.all_history else rev(repo, a.base)
        limit = ["--max-commits", str(a.max_commits or MAX_COMMITS)]
        what = (["--head", head, "--all-history", "--max-commits", "1000000"] if a.all_history else ["--base", base, "--head", head, *limit])
        scope = f"commits {(base or 'the first commit')[:12]}..{head[:12]}"
        emit(f"[leakcheck] {scope}: every commit, each read against each of its parents; private dir: {private_state(a, pdir)}")
        doc = _scan(a, pdir, work, what)
    except CouldNotRun as e:
        emit(f"[leakcheck] COULD NOT RUN: {e}")
        return 2
    for c in doc["commits"]:
        emit(f"  {'RED ' if c['findings'] else 'ok  '}  commit {c['commit'][:12]}: {len(c['parents'])} parent(s), {len(c['findings'])} finding(s)")
        for f in c["findings"]:
            emit(f"        commit {c['commit'][:12]} (against parent {f['parent']}): {f['where']}  [{f['rule']}]")
    for f in doc["findings"]:
        emit(f"        {f['where']}  [{f['rule']}]")
    _notes(doc)
    result = _verdict(doc)
    final = 0 if result == "green" else 1
    out = {"schema": "composeio-leakcheck-commits-report/2", "mode": "commits", "scope": scope, "result": result, "exit_code": final,
           "commits_in_range": None if doc.get("stopped") else len(doc["commits"]), "commits": doc["commits"], "findings": doc["findings"],
           "refusals": doc["refusals"], "kinds": doc["kinds"], "read": doc["read"], "structural_only": structural_only(a)}
    failed = _write_report(a.report, out)
    if failed:
        doc["refusals"].append(failed)
        result, final = ("red" if result == "red" else "refused"), 1
    took = f"{doc.get('seconds', 0)} s"
    for r in doc["refusals"]:
        emit(f"[leakcheck] REFUSED: {r}. No verdict on {scope}, exit 1")
    if result != "refused":
        n = len(doc["commits"])
        emit(f"[leakcheck] RESULT: {result.upper()}: {n} of {doc['read'].get('commits', 0)} commit(s) scanned ({scope}), {doc['findings_count']} finding(s) in "
             f"{sum(1 for c in doc['commits'] if c['findings'])} commit(s), {took}, exit {final}. The matched text is not printed.")
    return final


def _commits(a, repo, pdir, work):
    """`commits` with the structural-only note said before the scan and again beside the verdict, where it is read."""
    if structural_only(a):
        emit(STRUCTURAL_NOTE)
    final = _check_commits(a, repo, pdir, work)
    if structural_only(a):
        emit(STRUCTURAL_NOTE)
    return final


def tag_objects(repo, obj):
    """-> [raw text of each annotated tag object] from `obj` down through tags of tags (at most 8). Raises CouldNotRun for an object
    that is not a tag."""
    out = []
    while len(out) < 8:
        if git(repo, "cat-file", "-t", obj).strip() != "tag":
            break
        raw = git(repo, "cat-file", "tag", obj)
        out.append(raw)
        m = re.match(r"object ([0-9a-f]{40,64})\n", raw)
        if not m:
            break
        obj = m.group(1)
    if not out:
        raise CouldNotRun("the object named by --object is not an annotated tag")
    return out


def tag_findings(raw, work):
    """-> [(place, rule)] for one tag object's text: the structural rules over every reading of the whole object (the tagger line and
    the message) and the identity rule for its tagger. A place names a line, never the text; a tag with no tagger line has no identity to judge."""
    scan = _load("publication_scan")
    rules, problems = scan.load_terms([structural_terms(work)])
    if problems:
        raise CouldNotRun("the structural rules cannot be loaded: " + "; ".join(problems))
    content = scan.Content(rules, READ.Budget())
    content.read(raw.encode("utf-8", errors="surrogateescape"))
    if content.problems:
        raise CouldNotRun("a tag object could not be read: " + "; ".join(content.problems))
    found = [(f"line {n}" + (f" ({how})" if how else ""), rule) for n, rule, how in content.hits]
    for line in raw.split("\n\n", 1)[0].split("\n"):
        if line.startswith("tagger "):
            m = IDENTITY_LINE.fullmatch("committer " + line[len("tagger "):])
            found += [(w, r) for r, w in identity_problem("tagger", m, m.group(3) if m else "", 1)]
    return found


def _tag(a, repo, pdir, work):
    """`tag`: the annotated tag object (and a tag of a tag) that a push publishes, read with the structural rules alone."""
    emit(STRUCTURAL_NOTE)
    try:
        sha = a.object
        if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
            raise CouldNotRun("--object must be a whole object id")
        found = [(i, w, r) for i, raw in enumerate(tag_objects(repo, sha)) for w, r in tag_findings(raw, work)]
    except CouldNotRun as e:
        emit(f"[leakcheck] COULD NOT RUN: {e}")
        return 2
    for i, where, rule in found:
        emit(f"        tag object {sha[:12]} (level {i + 1}): {where}  [{rule}]")
    emit(f"[leakcheck] RESULT: {'RED' if found else 'GREEN'}: tag {sha[:12]}, {len(found)} finding(s), exit {1 if found else 0}. The matched text is not printed.")
    return 1 if found else 0


def _neutrality(a, repo, pdir, work, revision):
    """-> (findings, refusals, the guard's report or None, the note of a default run)."""
    if a.neutrality_terms:
        return neutrality_run(a, repo, pdir, work, revision)
    if a.neutrality_contexts:
        raise CouldNotRun("--neutrality-contexts needs --neutrality-terms")
    emit("[leakcheck] neutrality terms: NOT LOADED (off unless a run asks with --neutrality-terms)")
    return [], [], None


def _check(a, repo, pdir, work):
    """`diff` and `tree`: main()'s body, run inside the work folder main() owns."""
    try:
        if a.mode == "diff":
            base, head = rev(repo, a.base), rev(repo, a.head)
            revision = git(repo, "merge-base", base, head).strip()
            what = ["--base", base, "--head", head, "--net", "--max-commits", "1000000"] + (["--text", str(a.pr_text)] if a.pr_text else [])
            scope = f"diff {revision[:12]}..{head[:12]}"
        else:
            revision = rev(repo, a.rev)
            what, scope = ["--tree", revision], f"tree {revision[:12]}"
        doc = _scan(a, pdir, work, what)
    except CouldNotRun as e:
        emit(f"[leakcheck] COULD NOT RUN: {e}")
        return 2
    read = doc.get("read", {})
    emit(f"[leakcheck] {scope}: {read.get('commits', 0)} commit(s), {read.get('paths', 0)} added or changed path(s); "
         f"private dir: {'present' if pdir.is_dir() else 'MISSING'}")
    try:
        nfound, nrefused, guard = ([], [], None) if doc.get("stopped") else _neutrality(a, repo, pdir, work, revision)
    except CouldNotRun as e:
        emit(f"[leakcheck] COULD NOT RUN: {e}")
        return 2
    findings = [dict(f, where=f["where"].replace("text 1:", "pr-text.txt:")) for f in doc["findings"]]
    findings += [{"where": f"commit {c['commit'][:12]}: {f['where']}" + ("" if f["rule"] in (IDENTITY_RULE, MALFORMED_RULE) else " (commit-messages.txt)"), "rule": f["rule"]}
                 for c in doc["commits"] for f in c["findings"]]
    findings += nfound
    refusals = doc["refusals"] + nrefused
    for f in findings:
        emit(f"  {f['where']}  [{f['rule']}]")
    held = [f for f in findings if f["rule"] == EXCLUDE_RULE]
    if held:
        emit(f"[leakcheck] RED: {len(held)} path(s) named in {EXCLUDE} are in this {a.mode}; they never cross into this repository")
    _notes(doc)
    result = "red" if findings else ("green" if doc["result"] == "pass" and not refusals else "refused")
    final = 0 if result == "green" else 1
    out = {"schema": "composeio-leakcheck-report/2", "mode": a.mode, "scope": scope, "result": result, "exit_code": final, "findings": findings,
           "refusals": refusals, "kinds": doc["kinds"], "read": read, "guard": guard,
           "publish_exclude_findings": [{"where": f["where"], "line": 0, "rule": EXCLUDE_RULE} for f in held]}
    failed = _write_report(a.report, out)
    if failed:
        refusals.append(failed)
        result, final = ("red" if result == "red" else "refused"), 1
    for r in refusals:
        emit(f"[leakcheck] REFUSED: {r}. No verdict on {scope}, exit 1")
    eyes = (guard or {}).get("needs_eyes") or {}
    note = f", {_eyes_note(eyes)}" if eyes.get("count") else ""
    emit(f"[leakcheck] RESULT: {result.upper()} ({len(findings)} finding(s)), exit {final}{note}")
    return final


def _check_arguments(ap, a):
    if a.mode == "commits" and bool(a.base) == a.all_history:
        ap.error("commits needs --base, or --all-history")
    if structural_only(a) and a.private_dir:
        ap.error("--structural-only cannot be combined with --private-dir: it reads no private file")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="mode", required=True)
    d = sub.add_parser("diff")
    d.add_argument("--base", required=True)
    d.add_argument("--head", default="HEAD")
    d.add_argument("--pr-text")
    t = sub.add_parser("tree")
    t.add_argument("--rev", default="HEAD")
    c = sub.add_parser("commits")
    c.add_argument("--base")
    c.add_argument("--head", default="HEAD")
    c.add_argument("--max-commits", type=int, help=f"refuse a longer range (default {MAX_COMMITS})")
    c.add_argument("--all-history", action="store_true", help="every commit of HEAD's history, with no limit (by hand, never in the queue)")
    c.add_argument("--structural-only", action="store_true",
                   help="read no private file: only the public structural rules, identities, messages, file names and held paths (the pre-push hook)")
    g = sub.add_parser("tag", help="an annotated tag object, structural rules only (the pre-push hook)")
    g.add_argument("--object", required=True, help="the tag object's id")
    for s in (d, t, c, g):
        s.add_argument("--repo", default=".")
        s.add_argument("--private-dir")
        s.add_argument("--report", help="write the JSON report here")
        s.add_argument("--keep", action="store_true", help="keep the work folder (the objects read are in its scan/raw/ subfolder) and print its path")
    for s in (d, t):
        s.add_argument("--neutrality-terms", metavar="FILE",
                       help="ask for the neutrality rules: a freshly generated terms file (off otherwise; the environment never turns them on)")
        s.add_argument("--neutrality-contexts", metavar="FILE", help="its table of false-positive contexts (default: <private dir>/" + CONTEXTS_FILE + ")")
    a = ap.parse_args(argv)
    _check_arguments(ap, a)
    repo = pathlib.Path(a.repo).resolve()
    pdir = private_dir(repo, a.private_dir)
    # The work folder holds a copy of every object read (private-derived findings are not in it, the objects are): tools/workdir.py
    # removes it on every exit unless --keep or COMPOSEIO_KEEP_WORK=1 asks to keep it.
    body = {"commits": _commits, "tag": _tag}.get(a.mode, _check)
    return load_workdir().run_in_work_dir(WORK_PREFIX, "leakcheck", lambda w: body(a, repo, pdir, pathlib.Path(w)), keep=a.keep)


if __name__ == "__main__":
    sys.exit(main())
