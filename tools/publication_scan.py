#!/usr/bin/env python3
"""The SCANNING half of the publication scan: match a list of terms against everything a merge, or one tree, publishes.

    publication_scan.py --repo DIR --terms FILE [--terms FILE ...] --base REF --head REF [--net] [options]
    publication_scan.py --repo DIR --terms FILE [--terms FILE ...] --tree REF [options]
        --exceptions FILE            exact path, blob id and reason of each file that a person has read (may be empty)
        --scoped-exceptions FILE     the same format, but only the rules whose name starts with --scoped-rule-prefix skip that content
        --scoped-rule-prefix TEXT    the name prefix of the rules a scoped exception is for (default: structural-)
        --line-exceptions FILE       exact path, SHA-256 of one exact line (its text without the line end) and reason: in THAT file, and only
                                     in a line with exactly that text, no rule reads the line; every other line of the file, and the same
                                     line in any other file, are read as before
        --report FILE                the result as JSON: counts, findings (place and rule, never text), refusals
        --text FILE                  a text that is published with the change (a title and a description), repeatable
        --held-paths-file NAME       a file at the top of each tree that lists paths which must not be published;
        --held-paths-rule LABEL      an entry under one of them is a finding with this label
        --allow-merge-committer "NAME <ADDRESS>"   that committer is not matched on a commit with two or more parents
        --note-path PATH             say in the report when the change touches this exact path
        --max-commits N              refuse a longer range (default 200); --work DIR; --seconds N (git's time limit)
        --end-with-stdin             end (exit 1, no report) when standard input closes: a caller that dies takes the scan with it
    exit 0: a pass. Anything else is a refusal, with one sentence that says why (and the lines above it that say where).

Shared code: git and Python's standard library (3.12 or later), nothing else; it names no project and holds no term.
What is read, what is refused and what is not read is in publication_read.py, which does the reading.

A RANGE is read commit by commit: every commit reachable from head and not from base. For each one: the whole commit
object, and against EACH parent (the empty tree for a commit with none) every entry that the commit adds or changes: its
path, and the WHOLE new object behind it. Annotated tags that point into the range are read like commits. With --net only
the difference between the merge base and head is read, with the same commit objects. A TREE is read whole.

EVERY OBJECT IS WRITTEN FIRST, into <work>/raw under a numbered name, never under its own: the bytes written must equal
the object's size or the run is refused, and what is matched is what was written. The real paths stand in a table
(<work>/raw/paths, one a line; a finding names a path by its NUMBER) and are matched from there. No name of the change
can collide with another, leave the folder, or take a name of this tool's.

TERMS FILES. UTF-8, one rule a line, fields separated by a tab:  pattern <TAB> control <TAB> why [<TAB> name]
`pattern` is a Python regular expression, matched without regard to case against each line; `control` is a text the
pattern must match (a rule that misses its own control is refused: it would never fire); `name` is what a finding prints
(default `rule-<line>`). Blank lines and lines that start with `#` are not rules. A file that is missing, unreadable,
empty or holds a refused row is a refusal; so are two terms files with the same content.
EXCEPTIONS FILE. UTF-8, one a line:  path <TAB> blob id <TAB> reason. The CONTENT of exactly that object at exactly that
path is not matched (its path still is). Every exception that was used is printed. A changed file has another id.
A SCOPED EXCEPTIONS FILE has the same format and the same key (exact path and blob id), but it exempts that content from the rules whose name
starts with the given prefix only: every other rule still reads it.

A FINDING names the rule, the commit, the parent it was read against, and the place: `path #N <path>:<line>`, the header or
message line of a commit, or the line of a text. The matched text is never printed. A path that itself matches a rule, or
lies under a held path, is printed as stars; any other path is printed with only plain characters.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import sys
import tempfile
import threading
import time

HERE = pathlib.Path(__file__).resolve().parent
MAX_COMMITS = 200
PLAIN = re.compile(r"[^A-Za-z0-9 ._/+=@,~()\[\]-]")


def _load_reader():
    spec = importlib.util.spec_from_file_location("_publication_read", HERE / "publication_read.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


READ = _load_reader()
Refused = READ.Refused


# ---- terms and exceptions ---------------------------------------------------------------------------------------------------------

class Rule:
    __slots__ = ("name", "rx")

    def __init__(self, name, pattern):
        self.name, self.rx = name, re.compile(pattern, re.IGNORECASE)


def _row_rule(parts, n):
    """-> (Rule, None) or (None, the reason the row is refused). The reason never quotes the row."""
    if len(parts) < 3:
        return None, "malformed row (expected pattern, control, why)"
    name = parts[3].strip() if len(parts) > 3 and parts[3].strip() else f"rule-{n}"
    try:
        rule = Rule(name, parts[0].strip())
    except re.error:
        return None, "bad regular expression"
    if not rule.rx.search(parts[1]):
        return None, "the rule does not match its own control"
    return rule, None


def parse_terms(label, text):
    """-> (rules, problems) of one terms file's text."""
    rules, problems = [], []
    for n, raw in enumerate(text.splitlines(), 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        rule, why = _row_rule(raw.split("\t"), n)
        if rule:
            rules.append(rule)
        else:
            problems.append(f"{label}: line {n}: {why}")
    if not rules and not problems:
        problems.append(f"{label}: empty (no rule; comments and blank lines do not count)")
    return rules, problems


def load_terms(paths):
    """-> (rules, problems). Any problem is a refusal: a missing, unreadable or empty file, a refused row, two equal files."""
    rules, problems, seen = [], [], {}
    for k, path in enumerate(paths, 1):
        label = f"terms file {k}"
        try:
            data = pathlib.Path(path).read_bytes()
            text = data.decode("utf-8")
        except (OSError, UnicodeDecodeError) as e:
            problems.append(f"{label}: cannot be read as UTF-8 text ({type(e).__name__})")
            continue
        digest = hashlib.sha256(data).hexdigest()
        if digest in seen:
            problems.append(f"{label}: the same content as terms file {seen[digest]}")
        seen.setdefault(digest, k)
        found, bad = parse_terms(label, text)
        rules += found
        problems += bad
    if not paths:
        problems.append("no terms file was named")
    return rules, problems


def load_exceptions(path):
    """-> ({(path, blob id): reason}, problems)."""
    if path is None:
        return {}, []
    try:
        text = pathlib.Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        return {}, [f"exceptions file: cannot be read as UTF-8 text ({type(e).__name__})"]
    found, problems = {}, []
    for n, raw in enumerate(text.splitlines(), 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        parts = [p.strip() for p in raw.split("\t")]
        if len(parts) != 3 or not all(parts) or not READ.OBJECT_ID.fullmatch(parts[1]):
            problems.append(f"exceptions file: line {n}: expected path, blob id and reason, separated by tabs")
        else:
            found[(parts[0].encode("utf-8", errors="surrogateescape"), parts[1])] = parts[2]
    return found, problems


def load_line_exceptions(path):
    """-> ({path bytes: {SHA-256 hex of one exact line: reason}}, problems).  A named line is read by no rule: whoever writes a row has read the line."""
    if path is None:
        return {}, []
    try:
        text = pathlib.Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        return {}, [f"line exceptions file: cannot be read as UTF-8 text ({type(e).__name__})"]
    found, problems = {}, []
    for n, raw in enumerate(text.splitlines(), 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        parts = [p.strip() for p in raw.split("\t")]
        if len(parts) != 3 or not all(parts) or not re.fullmatch(r"[0-9a-f]{64}", parts[1]):
            problems.append(f"line exceptions file: line {n}: expected path, the SHA-256 of one line (64 lower-case hex digits) and reason, separated by tabs")
        else:
            found.setdefault(parts[0].encode("utf-8", errors="surrogateescape"), {})[parts[1]] = parts[2]
    return found, problems


# ---- matching ---------------------------------------------------------------------------------------------------------------------

def match(rules, numbered):
    """-> [(line number, rule name)] for every rule that matches a line of `numbered` ([(line number, text)])."""
    hits = []
    for n, line in numbered:
        if line:
            hits += [(n, r.name) for r in rules if r.rx.search(line)]
    return hits


def text_views(lines):
    """-> [(label, [(line number, text)])]: the lines themselves, their other forms, and each joined with the next."""
    out = [("", list(enumerate(lines, 1)))]
    forms, wrapped = READ.other_forms(lines), READ.joined(lines)
    if forms:
        out.append(("in another form", forms))
    if wrapped:
        out.append(("joined with the next line", wrapped))
    return out


def object_views(placed):
    """-> the views of a commit's or a tag's lines ([(place, text)]). Lines are joined with the next only inside the message and
    inside one header's own lines: a header joined with the header after it is no text that anybody reads."""
    lines = [t for _p, t in placed]
    keys = ["message" if p.startswith("message line") else p for p, _t in placed]
    wrapped = [(n, t) for n, t in READ.joined(lines) if keys[n - 1] == keys[n]]
    out = [("", list(enumerate(lines, 1))), ("in another form", READ.other_forms(lines)), ("joined with the next line", wrapped)]
    return [(view, numbered) for view, numbered in out if numbered]


def _say(*labels):
    return ", ".join(x for x in labels if x)


class Content:
    """What one object's bytes hold: every reading of them and of what is packed in them, the kinds met, what was unreadable."""

    def __init__(self, rules, budget, skip=frozenset()):
        self.rules, self.budget = rules, budget
        self.skip = skip                             # the SHA-256 of each line that no rule reads (a line exception)
        self.hits, self.kinds, self.problems = [], [], []

    def read(self, data, depth=0, label=""):
        try:
            kind = READ.kind_of(data)
        except READ.Unreadable as e:
            kind = None
            self.problems.append(_say(label, str(e)))
        self.kinds.append(kind or "refused")
        for reading, text in READ.texts(READ.without_pixels(data) if kind == "png" else data):
            lines = text.splitlines()
            skipped = self._skipped(lines)
            for view, numbered in text_views(lines):
                self.hits += [(n, rule, _say(label, reading, view)) for n, rule in self._match(numbered, skipped, view)]
        if kind:
            self._members(data, kind, depth, label)

    def _skipped(self, lines):
        """-> the numbers of the lines whose exact text a line exception names."""
        if not self.skip:
            return set()
        return {n for n, line in enumerate(lines, 1) if hashlib.sha256(line.encode("utf-8", errors="surrogatepass")).hexdigest() in self.skip}

    def _match(self, numbered, skipped, view):
        """-> match(), except that no rule reads a line that a line exception names (nor the text that a view joins to it)."""
        if not skipped:
            return match(self.rules, numbered)
        joined = view.startswith("joined")
        named = [(n, t) for n, t in numbered if n in skipped or (joined and n + 1 in skipped)]
        rest = [(n, t) for n, t in numbered if (n, t) not in named]
        return match(self.rules, rest)

    def _members(self, data, kind, depth, label):
        try:
            inside = READ.members(data, kind, self.budget)
            if inside and depth >= READ.MAX_DEPTH:
                raise READ.Unreadable(f"its packed content nests deeper than {READ.MAX_DEPTH} levels")
        except READ.Unreadable as e:
            self.problems.append(_say(label, str(e)))
            return
        for name, body in inside:
            self.read(body, depth + 1, _say(label, name))


# ---- one scan ---------------------------------------------------------------------------------------------------------------------

class Options:
    """What a caller may set. `allowed` is a set of (name, address) bytes; `held` is (file name, finding label) or None;
    `batch_bytes` is how many bytes of objects git is asked for at a time."""

    def __init__(self, **given):
        self.exceptions, self.allowed, self.held, self.noted = {}, set(), None, []
        self.scoped_exceptions, self.scoped_prefix = {}, "structural-"
        self.line_exceptions = {}                    # {path bytes: {SHA-256 of one exact line: reason}}
        self.max_commits, self.budget, self.batch_bytes = MAX_COMMITS, None, READ.BATCH_BYTES
        for key, value in given.items():
            if not hasattr(self, key):
                raise TypeError(key)
            setattr(self, key, value)


class Scan:
    """One run: add what is published (add_range, add_net, add_tree, add_text), then finish(). Problems that do not stop
    the reading are collected in `refusals`; every finding is kept as (subject, place, rule)."""

    def __init__(self, git, rules, work, options=None):
        self.git, self.rules, self.opt = git, rules, options or Options()
        self.raw = pathlib.Path(work) / "raw"
        self.raw.mkdir(parents=True)
        self.budget = self.opt.budget or READ.Budget()
        self.paths, self.numbers, self.masked = [], {}, set()
        self.entries, self.commits, self.parents = [], [], {}
        self.found = collections.defaultdict(list)       # subject -> [(place, rule)]; a subject is ("commit", id), ("blob", id) ...
        self.refusals, self.kinds, self.noted, self.used, self.scoped_used = [], collections.Counter(), {}, [], []
        self.line_used = []
        self.read_bytes, self.files, self.labels, self.held_files = 0, 0, [], {}
        self.commits_read, self.base_held = 0, set()

    # -- what is published --

    def number(self, path):
        if path not in self.numbers:
            self.paths.append(path)
            self.numbers[path] = len(self.paths)
        return self.numbers[path]

    def _pair(self, commit, against, old, new):
        """Record every entry that `new` adds to or changes in `old`; `commit` and `against` say how a finding names them."""
        added = []
        for path, mode, oid in READ.changes(self.git, old, new):
            added.append((path, self.number(path)))
            self.entries.append((commit, against, self.number(path), mode, oid))
            if path in self.opt.noted:
                self.noted.setdefault(path, []).append(commit)
        if self.opt.held:
            self._held(commit, against, added, self.base_held | self._held_in(old) | self._held_in(new))

    def _held_in(self, tree):
        """-> the paths that the held-paths file of one tree names (none without the file)."""
        ref = READ.listing(self.git, tree).get(self.opt.held[0].encode("utf-8"))
        if not ref or ref[0] == READ.SUBMODULE_MODE:
            return set()
        if ref[1] not in self.held_files:
            self.held_files[ref[1]] = held_prefixes(next(READ.objects(self.git, [ref[1]]))[2])
        return self.held_files[ref[1]]

    def _held(self, commit, against, added, prefixes):
        """An added or changed entry under a held path is a finding of its own, and its path is masked. The caller asks three
        lists: that of the base (a change that takes an entry out for a while holds nothing back by it), of the commit, of its parent."""
        for path, n in added:
            if any(path.startswith(p) if p.endswith(b"/") else path == p for p in prefixes):
                self.masked.add(n)
                self.found[("held", commit, against, n)].append(("", self.opt.held[1]))

    def _objects(self, shas):
        """Read the commit objects of the range -> {id: parent ids}; each object's lines are matched, a bad one is refused."""
        for sha, kind, raw in READ.objects(self.git, shas):
            if kind != "commit":
                raise Refused(f"object {sha[:12]} of the range is not a commit")
            try:
                self.parents[sha] = READ.commit_parents(READ.split_object(raw)[0])
            except ValueError:
                raise Refused(f"commit {sha[:12]} cannot be read: its header is not a commit's") from None
            merge = len(self.parents[sha]) >= 2
            self._object(("commit", sha), raw, self.opt.allowed if merge else ())
            self.commits_read += 1
        known = READ.object_sizes(self.git, sorted({p for ps in self.parents.values() for p in ps}) or shas[:1])
        if any(kind != "commit" for kind, _size in known.values()):
            raise Refused("a commit of the range has a parent that is not a commit")
        for tag, kind, raw in READ.objects(self.git, READ.annotated_tags(self.git, set(shas))):
            self._object(("tag", tag), raw, ())

    def _object(self, subject, raw, allowed):
        self._write(raw, f"{subject[0]} {subject[1][:12]}")
        readings, problem = READ.object_readings(raw, allowed)
        if problem:
            self.refusals.append(f"{subject[0]} {subject[1][:12]}: {problem}")
        for reading, placed in readings:
            for view, numbered in object_views(placed):
                self.found[subject] += [(_say(placed[n - 1][0], reading, view), rule) for n, rule in match(self.rules, numbered)]

    def _range(self, base, head):
        READ.preflight(self.git)
        shas = READ.commits_between(self.git, base, head)
        if not shas:
            raise Refused("the range holds no commit (a scan of nothing is never a pass)")
        if len(shas) > self.opt.max_commits:
            raise Refused(f"the range holds {len(shas)} commits, more than {self.opt.max_commits}: split the change")
        self._objects(shas)
        self.commits = shas
        return shas

    def add_range(self, base, head):
        """Every commit reachable from head and not from base (all of head's history when base is None), each against each parent."""
        empty = READ.empty_tree(self.git)
        shas = self._range(base, head)
        if base and self.opt.held:
            self.base_held = self._held_in(base)
        for sha in shas:
            for parent in self.parents[sha] or [None]:
                self._pair(sha, parent[:12] if parent else "none", parent or empty, sha)

    def add_net(self, base, head, tip=None):
        """The difference between `base` and `head` as one step, and the commit objects of the commits between them. `tip` is the
        commit whose list of held paths counts as the base's, when that is not `base` itself (the merge base)."""
        self._range(base, head)
        if self.opt.held:
            self.base_held = self._held_in(tip or base)
        self._pair(None, base[:12], base, head)

    def add_tree(self, rev):
        """One tree, whole: every entry of it."""
        READ.preflight(self.git)
        self._pair(None, "none", READ.empty_tree(self.git), rev)
        if not self.entries:
            raise Refused("the tree holds no file (a scan of nothing is never a pass)")

    def add_text(self, label, data):
        content = Content(self.rules, self.budget)
        content.read(self._write(data, label))
        self.found[("text", label)] += [(f"{n}" + (f" ({how})" if how else ""), rule) for n, rule, how in content.hits]
        self.refusals += [f"{label}: {problem}" for problem in content.problems]

    # -- reading it --

    def _write(self, data, label):
        """Write one object into the scan folder under the next numbered name and read it back: what is matched is what is
        there, and a size that differs is a refusal."""
        self.files += 1
        self.labels.append(label)
        dst = self.raw / f"b{self.files:06d}"
        dst.write_bytes(data)
        back = dst.read_bytes()
        if len(back) != len(data) or dst.stat().st_size != len(data):
            raise Refused("the bytes written into the scan folder differ in size from the object")
        self.read_bytes += len(back)
        return back

    def _paths(self):
        """The table of paths: line N is path N. A line end inside a path is a space there, so the table keeps its numbering."""
        lines = [READ.split_lines(p.decode("utf-8", errors="replace")) for p in self.paths]
        table = [" ".join(parts) for parts in lines]
        (self.raw / "paths").write_text("\n".join(table) + "\n", encoding="utf-8", errors="replace")
        latin = [p.decode("latin-1") if READ.decode_strict(p, "utf-8") is None else "" for p in self.paths]
        views = [("", list(enumerate(table, 1))), ("in another form", READ.other_forms(table)),
                 ("as latin-1", list(enumerate(latin, 1)) + READ.other_forms(latin))]
        for view, numbered in views:
            for n, rule in match(self.rules, numbered):
                self.masked.add(n)
                self.found[("path", n)].append((view, rule))

    def _blobs(self):
        wanted, excepted, narrow, lined = {}, set(), {}, {}
        for _c, _a, n, mode, oid in self.entries:
            if mode == READ.SUBMODULE_MODE:
                continue
            key = (self.paths[n - 1], oid)
            if key in self.opt.exceptions:
                excepted.add((n, oid))
            elif key in self.opt.scoped_exceptions:
                narrow.setdefault(oid, set()).add(n)
            elif key[0] in self.opt.line_exceptions:
                lined.setdefault(oid, []).append((n, frozenset(self.opt.line_exceptions[key[0]])))
            else:
                wanted.setdefault(oid, n)
        # a blob that any other entry reads in full is read by every rule: a scoped exception never narrows what that entry needs
        # (a path with a line exception needs every rule on every line but the named one, so it counts here too)
        lined = {oid: items for oid, items in lined.items() if oid not in wanted}
        narrow = {oid: ns for oid, ns in narrow.items() if oid not in wanted and oid not in lined}
        # a blob that is also at a path without a line exception is read in full; a blob at two listed paths skips only the lines both name
        skip = {oid: frozenset.intersection(*(h for _n, h in items)) for oid, items in lined.items()}
        self.line_used = sorted((n, oid) for oid, items in lined.items() for n, _h in items)
        self.used, came = sorted(excepted), set()
        self.scoped_used = sorted((n, oid) for oid, ns in narrow.items() for n in ns)
        first = {**{oid: min(ns) for oid, ns in narrow.items()}, **{oid: min(n for n, _h in items) for oid, items in lined.items()}, **wanted}
        reduced = [r for r in self.rules if not r.name.startswith(self.opt.scoped_prefix)]
        for oid, kind, data in READ.objects(self.git, list(first), self.opt.batch_bytes):
            came.add(oid)
            if kind != "blob":
                raise Refused(f"object {oid[:12]} is listed as a file and is not one")
            content = Content(self.rules if oid in wanted or oid in lined else reduced, self.budget, skip.get(oid, frozenset()))
            content.read(self._write(data, f"path #{first[oid]} {shown(self, first[oid])}"))
            self.kinds.update(content.kinds)
            self.found[("blob", oid)] = [(f"{n}" + (f" ({label})" if label else ""), rule) for n, rule, label in content.hits]
            for problem in content.problems:
                self.refusals.append(f"path #{first[oid]}: {problem}")
        if came != set(first):
            raise Refused(f"{len(came)} files were read and {len(first)} were to be read")

    def finish(self):
        self._paths()
        self._blobs()
        return self


def held_prefixes(data):
    """-> the paths that a held-paths file names, as bytes: one a line, `#` starts a comment, a line `#PENDING ...` is not yet held.
    Raises Refused for a file with a zero byte: in UTF-16, say, every line of it would be read wrongly and hold nothing."""
    if b"\0" in data:
        raise Refused("the file that lists the held paths holds a zero byte: it must be UTF-8 text")
    lines = data.removeprefix(b"\xef\xbb\xbf").splitlines()
    return {path for path in (line.partition(b"#")[0].strip() for line in lines) if path}


# ---- the result -------------------------------------------------------------------------------------------------------------------

def shown(scan, n):
    """How path N is printed: as stars when it matched a rule or is held, else with every character that is not plain as `?`."""
    text = scan.paths[n - 1].decode("utf-8", errors="replace")
    return re.sub(r"[^/]", "*", text) if n in scan.masked else PLAIN.sub("?", text)


def entry_findings(scan, entry):
    """-> [{"parent", "where", "rule"}] of one entry: its held path, its path, the content behind it."""
    commit, against, n, _mode, oid = entry
    name = f"path #{n} {shown(scan, n)}"
    out = [{"parent": against, "where": f"{name}:0", "rule": rule} for _p, rule in scan.found.get(("held", commit, against, n), [])]
    out += [{"parent": against, "where": f"{name}:0" + (f" ({view})" if view else ""), "rule": rule} for view, rule in scan.found.get(("path", n), [])]
    if (n, oid) not in scan.used:
        out += [{"parent": against, "where": f"{name}:{place}", "rule": rule} for place, rule in scan.found.get(("blob", oid), [])]
    return out


def _unique(items):
    seen, out = set(), []
    for item in items:
        key = (item["parent"], item["where"], item["rule"])
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def result(scan):
    """-> the report of a finished scan, as a dict that holds no matched text and no path that matched."""
    commits = []
    for sha in scan.commits:
        own = [{"parent": "-", "where": place, "rule": rule} for place, rule in scan.found.get(("commit", sha), [])]
        for entry in [e for e in scan.entries if e[0] == sha]:
            own += entry_findings(scan, entry)
        commits.append({"commit": sha, "parents": scan.parents.get(sha, []), "findings": _unique(own)})
    other = []
    for entry in [e for e in scan.entries if e[0] is None]:
        other += entry_findings(scan, entry)
    for subject, hits in scan.found.items():
        if subject[0] in ("tag", "text"):
            head = f"tag {subject[1][:12]}: " if subject[0] == "tag" else f"{subject[1]}:"
            other += [{"parent": "-", "where": f"{head}{place}", "rule": rule} for place, rule in hits]
    count = sum(len(c["findings"]) for c in commits) + len(_unique(other))
    if scan.commits_read != len(scan.commits):
        scan.refusals.append(f"{scan.commits_read} commits were read and {len(scan.commits)} were listed")
    return {"schema": "publication-scan-report/1", "result": "pass" if not count and not scan.refusals else "refused",
            "findings_count": count, "commits": commits, "findings": _unique(other), "refusals": list(scan.refusals),
            "kinds": dict(sorted(scan.kinds.items())),
            "read": {"commits": scan.commits_read, "paths": len(scan.paths), "objects": scan.files, "bytes": scan.read_bytes,
                     "unpacked_bytes": scan.budget.limit - scan.budget.left, "rules": len(scan.rules)},
            "objects": list(scan.labels),
            "exceptions_used": [f"path #{n} {shown(scan, n)}" for n, _oid in scan.used],
            "scoped_exceptions_used": [f"path #{n} {shown(scan, n)}" for n, _oid in scan.scoped_used],
            "line_exceptions_used": [f"path #{n} {shown(scan, n)}" for n, _oid in scan.line_used],
            "noted_paths": {p.decode("utf-8", errors="replace"): [c[:12] if c else "the difference" for c in cs] for p, cs in scan.noted.items()}}


def sentence(doc):
    """The one sentence of a refusal."""
    if doc["findings_count"]:
        return f"{doc['findings_count']} finding(s) of the terms in what would be published" + (
            f", and {len(doc['refusals'])} thing(s) that could not be read" if doc["refusals"] else "")
    return doc["refusals"][0] + (f" (and {len(doc['refusals']) - 1} more)" if len(doc["refusals"]) > 1 else "")


def stopped(reason, started=None):
    """The report of a scan that could not go on."""
    return {"schema": "publication-scan-report/1", "result": "refused", "findings_count": 0, "commits": [], "findings": [],
            "refusals": [reason], "kinds": {}, "read": {}, "exceptions_used": [], "scoped_exceptions_used": [], "noted_paths": {}, "stopped": True,
            **({"seconds": round(time.monotonic() - started, 1)} if started else {})}


# ---- the command line -------------------------------------------------------------------------------------------------------------

def arguments(argv):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", default=".")
    ap.add_argument("--terms", action="append", default=[])
    ap.add_argument("--base")
    ap.add_argument("--head")
    ap.add_argument("--net", action="store_true")
    ap.add_argument("--all-history", action="store_true", help="with --head: every commit of its history (no --base)")
    ap.add_argument("--tree")
    ap.add_argument("--exceptions")
    ap.add_argument("--scoped-exceptions")
    ap.add_argument("--scoped-rule-prefix", default="structural-")
    ap.add_argument("--line-exceptions")
    ap.add_argument("--report")
    ap.add_argument("--text", action="append", default=[])
    ap.add_argument("--held-paths-file")
    ap.add_argument("--held-paths-rule", default="held-path")
    ap.add_argument("--allow-merge-committer", action="append", default=[])
    ap.add_argument("--note-path", action="append", default=[])
    ap.add_argument("--max-commits", type=int, default=MAX_COMMITS)
    ap.add_argument("--seconds", type=int, default=READ.GIT_SECONDS)
    ap.add_argument("--work")
    ap.add_argument("--end-with-stdin", action="store_true")
    a = ap.parse_args(argv)
    ranged = bool(a.head) and (bool(a.base) != a.all_history)
    if ranged == bool(a.tree) or (a.net and not a.base):
        ap.error("name --base and --head (or --head and --all-history), or --tree")
    return a


def _options(a):
    exceptions, problems = load_exceptions(a.exceptions)
    line, more_lines = load_line_exceptions(a.line_exceptions)
    problems += more_lines
    scoped, more = load_exceptions(a.scoped_exceptions)
    problems += [p.replace("exceptions file", "scoped exceptions file", 1) for p in more]
    allowed = set()
    for text in a.allow_merge_committer:
        m = re.fullmatch(r"(.*) <([^<>]*)>", text)
        if not m:
            problems.append("--allow-merge-committer: expected NAME <ADDRESS>")
        else:
            allowed.add((m.group(1).encode("utf-8"), m.group(2).encode("utf-8")))
    held = (a.held_paths_file, a.held_paths_rule) if a.held_paths_file else None
    noted = [p.encode("utf-8") for p in a.note_path]
    return Options(exceptions=exceptions, scoped_exceptions=scoped, scoped_prefix=a.scoped_rule_prefix, line_exceptions=line, allowed=allowed, held=held,
                   noted=noted, max_commits=a.max_commits), problems


def _add(scan, git, a):
    def commit(ref):
        sha = READ.resolve(git, ref)
        if sha is None:
            raise Refused("a name that was given for a commit does not resolve to one in this repository")
        return sha
    if a.tree:
        scan.add_tree(commit(a.tree))
    elif a.net:
        tip, head = commit(a.base), commit(a.head)
        scan.add_net(git.read("merge-base", tip, head).decode("ascii", errors="replace").strip(), head, tip)
    else:
        scan.add_range(commit(a.base) if a.base else None, commit(a.head))
    for k, path in enumerate(a.text, 1):
        scan.add_text(f"text {k}", pathlib.Path(path).read_bytes())


def run(a, work):
    """-> the report (a dict) of the scan that the arguments ask for. Never raises for what it reads: that is a refusal."""
    started = time.monotonic()
    rules, problems = load_terms(a.terms)
    options, more = _options(a)
    if problems + more:
        return stopped("; ".join(problems + more), started)
    try:
        git = READ.Git(pathlib.Path(a.repo).resolve(), a.seconds)
        scan = Scan(git, rules, work, options)
        _add(scan, git, a)
        doc = result(scan.finish())
    except Refused as e:
        return stopped(str(e), started)
    except Exception as e:  # noqa: BLE001 -- whatever goes wrong inside is a refusal without a path, never a traceback and never a pass
        return stopped(f"an error inside the scan ({type(e).__name__} at line {e.__traceback__.tb_lineno if e.__traceback__ else 0})", started)
    doc["seconds"] = round(time.monotonic() - started, 1)
    return doc


def _end_with_stdin():
    """Wait until standard input closes, then end this process and every git it runs. (os.read, not sys.stdin: a thread that waits
    in a buffered file can abort Python when it ends.)"""
    while os.read(0, 1):
        pass
    READ.end_running()
    os._exit(1)


def main(argv=None):
    a = arguments(argv)
    if a.end_with_stdin:
        threading.Thread(target=_end_with_stdin, daemon=True).start()
    if a.work:
        doc = run(a, a.work)
    else:
        with tempfile.TemporaryDirectory(prefix="publication-scan-") as work:
            doc = run(a, work)
    if a.report:
        try:
            pathlib.Path(a.report).write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
        except OSError as e:
            doc = stopped(f"the report cannot be written ({type(e).__name__})")
    for c in doc["commits"]:
        for f in c["findings"]:
            print(f"  commit {c['commit'][:12]} (against parent {f['parent']}): {f['where']}  [{f['rule']}]")
    for f in doc["findings"]:
        print(f"  {f['where']}  [{f['rule']}]")
    for r in doc["refusals"]:
        print(f"  could not vouch: {r}")
    if doc["result"] == "pass":
        r = doc["read"]
        print(f"PASS: {r['commits']} commit(s), {r['paths']} path(s), {r['objects']} object(s), {r['rules']} rule(s); no rule matched.")
        return 0
    print(f"REFUSED: {sentence(doc)}.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
