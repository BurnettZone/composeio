"""Scratch repositories for the leak check's tests, written with git's plumbing so that a test can make ANY object that a
push could carry: a path with a newline in it, a commit header of its own, a tree entry named `..`.

Everything here is made up. The vocabulary below is the tests' own: no rule of it names anything real.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
LEAKCHECK = REPO / "tools" / "leakcheck.py"
TERM = "zorblaxcorp"
PHRASE = "quux widgets"
UMLAUT = "m\u00fcllerzorb"
T = TERM.encode()
GITHUB_ADDRESS = "@".join(("noreply", "github.com"))      # in parts: no file holds an address that a rule would find
NOREPLY_DOMAIN = "users.noreply." + "github.com"
NOREPLY = "@".join(("a", NOREPLY_DOMAIN))                 # the made-up noreply address that the tests' commits are written with
VOCABULARY = ("(?i)zorblaxcorp\tZorblaxCorp\tmade up\tmade-up-term\n"
              "(?i)quux widgets\tQuux Widgets\tmade up, two words\tmade-up-phrase\n"
              "m\u00fcllerzorb\tm\u00fcllerzorb\tmade up, not ASCII\tmade-up-umlaut\n")
DENYLIST = ("(?i)flimflamhost\tflimflamhost\tmade up\tmade-up-host\n"
            f"(?i)\\b{re.escape(GITHUB_ADDRESS)}\t{GITHUB_ADDRESS}\tmade up: an address rule\tmade-up-address\n")
WHO = (b"a", NOREPLY.encode())


def clean_env(tmp, **extra):
    """An environment in which git reads no configuration of the machine and the tools write under `tmp`."""
    home = pathlib.Path(tmp) / "home"
    home.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "COMPOSEIO_", "FACTLATTICE_"))}
    env.update(HOME=str(home), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", TMPDIR=str(tmp), PYTHONDONTWRITEBYTECODE="1")
    env.update(extra)
    return env


def private_dir(tmp):
    private = pathlib.Path(tmp) / "private"
    if not private.exists():
        private.mkdir()
        (private / "publish-vocabulary.tsv").write_text(VOCABULARY, encoding="utf-8")
        (private / "disclosure-denylist.tsv").write_text(DENYLIST, encoding="utf-8")
    return private


class Scratch:
    """One scratch repository with a clean base commit. Files are {path bytes: content bytes | (mode bytes, content or id)}."""

    def __init__(self, tmp, name="repo", base_files=None):
        self.tmp = pathlib.Path(tmp)
        self.env = clean_env(tmp)
        self.path = self.tmp / name
        self.path.mkdir()
        self.git("init", "-q", "-b", "main")
        self.clean = dict(base_files or {b"README": b"clean\n"})
        self.base = self.commit(self.clean, [])

    def git(self, *args, data=None, check=True, env=None):
        p = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=self.path, input=data, capture_output=True,
                           env=env or self.env, timeout=120)
        assert not check or p.returncode == 0, p.stderr.decode(errors="replace")
        return p.stdout.strip().decode("ascii", errors="replace")

    def blob(self, data):
        return self.git("hash-object", "-w", "--stdin", data=data).encode()

    def tree(self, files):
        here, below = {}, {}
        for path, value in files.items():
            first, slash, rest = path.partition(b"/")
            if slash:
                below.setdefault(first, {})[rest] = value
            else:
                here[path] = value
        rows = []
        for name, value in here.items():
            mode, content = value if isinstance(value, tuple) else (b"100644", value)
            link = mode == b"160000"
            rows.append(mode + (b" commit " if link else b" blob ") + (content if link else self.blob(content)) + b"\t" + name + b"\0")
        for name, sub in below.items():
            rows.append(b"040000 tree " + self.tree(sub) + b"\t" + name + b"\0")
        return self.git("mktree", "-z", "--missing", data=b"".join(rows)).encode()

    def commit(self, files, parents, msg=b"clean message\n", **how):
        """A commit object written as given. how: extra (header lines), author and committer ((name, address)), tree, when."""
        tree = how.get("tree") or self.tree(files)
        when = how.get("when", b"1700000000")
        ident = [b"%s %s <%s> %s +0000\n" % (role, *how.get(key, WHO), when) for role, key in ((b"author", "author"), (b"committer", "committer"))]
        raw = b"tree " + tree + b"\n" + b"".join(b"parent " + p.encode() + b"\n" for p in parents) + b"".join(ident) + how.get("extra", b"") + b"\n" + msg
        return self.git("hash-object", "-t", "commit", "-w", "--stdin", "--literally", data=raw)

    def planted(self, files, **how):
        """-> (a, b): commit a adds `files` to the clean base, commit b goes back to the clean files."""
        a = self.commit({**self.clean, **files}, [self.base], **how)
        return a, self.commit(self.clean, [a])


class Result:
    def __init__(self, proc, report):
        self.rc = proc.returncode
        self.out = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
        self.text = report.read_text(encoding="utf-8", errors="replace") if report.exists() else ""
        try:
            self.doc = json.loads(self.text) if self.text else {}
        except ValueError:
            self.doc = {}
        self.result = self.doc.get("result")

    @property
    def findings(self):
        """Every finding of the run as (commit or None, where, rule)."""
        per_commit = [(c.get("commit"), f.get("where", ""), f.get("rule")) for c in self.doc.get("commits", []) for f in c.get("findings", [])]
        net = [(None, f.get("where", ""), f.get("rule")) for f in self.doc.get("findings", [])]
        return per_commit + net

    def shows(self, *terms):
        """True when one of `terms` is printed or reported, in any case."""
        both = (self.out + self.text).lower()
        return any(t.lower() in both for t in terms)


def run_tool(mode, scratch, base, head, *extra, **how):
    """Run `leakcheck.py <mode>` over base..head of a scratch repository, as the queue does (a process of its own).
    how: env (another environment), tool (another copy of leakcheck.py)."""
    env, tool = how.get("env"), how.get("tool", LEAKCHECK)
    report = scratch.tmp / f"report-{mode}.json"
    if report.exists():
        report.unlink()
    cmd = [sys.executable, "-I", str(tool), mode, "--repo", str(scratch.path), "--base", base, "--head", head,
           "--private-dir", str(private_dir(scratch.tmp)), "--report", str(report), *extra]
    return Result(subprocess.run(cmd, capture_output=True, env=env or scratch.env, timeout=300), report)


def both_scans(scratch, a, b):
    """-> (`commits` over base..b, `diff` over base..a): the scan of each commit, and the scan of the net difference of the planting commit."""
    return run_tool("commits", scratch, scratch.base, b), run_tool("diff", scratch, scratch.base, a)
