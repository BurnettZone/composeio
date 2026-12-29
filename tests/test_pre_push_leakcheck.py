"""The pre-push leak check: `.githooks/pre-push` runs the merge gate's own tool, `tools/leakcheck.py commits --structural-only`, over the
commits a push adds, with the public structural rules (`tools/leakcheck_structural_rules.tsv`) and no private file.

Each case builds a scratch repository that holds copies of the hook and the tools, pushes to a local bare repository with
`-c core.hooksPath=.githooks` (so the real hook runs under real git and nothing is configured), and reads what the hook said. Every
test value is made up and built in parts: no file holds a whole address, private address or key. HOME and GIT_CONFIG_GLOBAL point into the
test's own folder (asserted), the scratch repositories have no hook but the one under test, and every subprocess has a timeout.
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
TIMEOUT = 120
ZEROS = "0" * 40
COPIED = (".githooks/pre-push", "tools/leakcheck.py", "tools/leakcheck_structural_rules.tsv", "tools/leakcheck_structural_exceptions.tsv",
          "tools/leakcheck_structural_line_exceptions.tsv", "tools/publication_read.py",
          "tools/publication_scan.py", "tools/workdir.py", "tools/disclosure_guard.py")
NOREPLY = "@".join(("tester", "users.noreply." + "github.com"))


def at(local, domain):
    return "@".join((local, domain))


def dots(*parts):
    return ".".join(parts)


MAIL = at("jane.roe", "mail.corp-test" + ".org")
LAN10, LAN172, LAN192 = dots("10", "20", "30", "40"), dots("172", "20", "30", "40"), dots("192", "168", "30", "40")
HOME_PATH = "/" + "Use" + "rs/" + "jdoe/" + "work"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def env_for(tmp, **extra):
    home = tmp / "home"
    home.mkdir(exist_ok=True)
    (home / "gitconfig").write_text("")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "COMPOSEIO_", "FACTLATTICE_", "GNOMON_"))}
    env.update(HOME=str(home), GIT_CONFIG_GLOBAL=str(home / "gitconfig"), GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
               PYTHONDONTWRITEBYTECODE="1", TMPDIR=str(tmp), GIT_AUTHOR_NAME="T", GIT_COMMITTER_NAME="T",
               GIT_AUTHOR_EMAIL=NOREPLY, GIT_COMMITTER_EMAIL=NOREPLY)
    env.update(extra)
    assert pathlib.Path(env["HOME"]).resolve().is_relative_to(tmp.resolve())
    assert pathlib.Path(env["GIT_CONFIG_GLOBAL"]).resolve().is_relative_to(tmp.resolve())
    return env


class Lab:
    """A work clone with copies of the hook and the tools, and a local bare remote that already holds `main`."""

    def __init__(self, tmp, name="work"):
        self.tmp, self.env = tmp, env_for(tmp)
        self.remote, self.path = tmp / "remote.git", tmp / name
        self.sh(tmp, "git", "init", "-q", "--bare", str(self.remote))
        self.path.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", str(self.remote))
        for rel in COPIED:
            if (REPO / rel).is_file():
                (self.path / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(REPO / rel, self.path / rel)
        self.commit({"README.txt": "hello\n"}, "base")
        self.git("push", "-q", "origin", "main")

    def sh(self, cwd, *args, env=None, check=True, stdin=None):
        p = subprocess.run(list(args), cwd=cwd, env=env or self.env, capture_output=True, text=True, timeout=TIMEOUT, input=stdin)
        if check:
            assert p.returncode == 0, (args, p.stdout, p.stderr)
        return p

    def git(self, *args, **kw):
        return self.sh(self.path, "git", *args, **kw)

    def write(self, files):
        for name, data in files.items():
            target = self.path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink() or (target.exists() and data is None):
                target.unlink()
            if data is not None:
                target.write_bytes(data if isinstance(data, bytes) else data.encode())

    def commit(self, files, message="c", env=None):
        self.write(files)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message, "--allow-empty", env=env or self.env)
        return self.git("rev-parse", "HEAD").stdout.strip()

    def push(self, *refspec, env=None, force=False):
        args = ["-c", "core.hooksPath=.githooks", "push", *(["-f"] if force else []), "origin", *refspec]
        p = self.git(*args, check=False, env=env)
        return p.returncode, p.stdout + p.stderr

    def remote_ref(self, ref):
        p = self.sh(self.remote, "git", "rev-parse", "--verify", "-q", ref, check=False)
        return p.stdout.strip() or None


@pytest.fixture()
def lab(tmp_path):
    return Lab(tmp_path)


def findings(out):
    """-> [(file name, line, rule)] from the lines of a finding."""
    return [(m[0], int(m[1]), m[2]) for m in re.findall(r"path #\d+ (\S+):(\d+)[^\[]*\[([^\]]+)\]", out)]


def refused(lab, files, branch="feat", message="c", env=None):
    """Commit `files` on a new branch, push it: -> (exit code, output) with the push's remote branch asserted absent on refusal."""
    lab.git("switch", "-q", "-c", branch)
    lab.commit(files, message, env=env)
    rc, out = lab.push(branch)
    if rc != 0:
        assert lab.remote_ref(f"refs/heads/{branch}") is None, out
    return rc, out


# ---------------------------------------------------------------------- what the hook is and says

def test_hook_is_tracked_executable_and_a_check_on_a_clean_push_says_what_it_did_not_run(lab):
    mode = subprocess.run(["git", "ls-files", "-s", ".githooks/pre-push"], cwd=REPO, capture_output=True, text=True, timeout=TIMEOUT).stdout
    assert mode.startswith("100755"), "the hook must be tracked and executable, or git skips it without a word"
    lab.git("switch", "-q", "-c", "feat")
    lab.commit({"a.txt": "nothing to see\n"})
    rc, out = lab.push("feat")
    assert rc == 0, out
    assert "STRUCTURAL-ONLY" in out and "did NOT run" in out and "private-term" in out
    assert "RESULT: GREEN" in out
    assert lab.remote_ref("refs/heads/feat")


def test_the_hook_text_holds_no_absolute_home_path():
    text = (REPO / ".githooks" / "pre-push").read_text()
    assert "/Users/" not in text and "/home/" not in text


def test_hook_refuses_when_the_tool_is_missing(lab):
    (lab.path / "tools" / "leakcheck.py").unlink()
    lab.git("switch", "-q", "-c", "feat")
    lab.commit({"a.txt": "x\n"})
    rc, out = lab.push("feat")
    assert rc != 0 and "REFUSING" in out and "nothing was checked" in out
    assert lab.remote_ref("refs/heads/feat") is None


def test_a_rules_file_whose_control_misses_its_rule_refuses_and_prints_no_pattern(lab):
    rules = lab.path / "tools" / "leakcheck_structural_rules.tsv"
    rules.write_text("zork+\tnomatch\tmade up\tmade-up-rule\n")
    rc, out = refused(lab, {"a.txt": "x\n"})
    assert rc != 0 and "own control" in out
    assert "zork" not in out and "nomatch" not in out


# ---------------------------------------------------------------------- one scanner: the gate's own tool

@pytest.mark.parametrize("files, rule", [
    ({"a.txt": f"contact {MAIL}\n"}, "structural-email"),
    ({"a.txt": f"line one\n++ {MAIL}\nline three\n"}, "structural-email"),          # a content line that starts with ++
    ({"a.txt": f"+++ b/x\n+{MAIL}\n"}, "structural-email"),
    ({'we"ird.txt': f"host {LAN192}\n"}, "structural-private-ip-192"),               # a name git writes quoted
    ({"tab\there.txt": f"host {LAN10}\n"}, "structural-private-ip-10"),
    ({"bin.dat": f"host {LAN172}".encode() + b"\0\1\2tail"}, "structural-private-ip-172"),   # a NUL byte: git shows no + lines
    ({".gitattributes": "* -diff\n", "x.txt": f"host {LAN10}\n"}, "structural-private-ip-10"),
    ({"p/q.txt": f"root {HOME_PATH}/x\n"}, "absolute-home-path"),
])
def test_the_bypasses_of_a_diff_parser_do_not_exist_here(lab, files, rule):
    rc, out = refused(lab, files)
    assert rc != 0, out
    assert rule in out and "RESULT: RED" in out


def test_findings_name_places_and_never_print_the_matched_text(lab):
    lab.git("switch", "-q", "-c", "feat")
    lab.commit({"a.txt": f"mail {MAIL}\nhost {LAN10}\nhost {LAN172}\nhost {LAN192}\n"})
    rc, out = lab.push("feat")
    assert rc != 0
    for text in (MAIL, "jane.roe", LAN10, LAN172, LAN192, "30.40"):
        assert text not in out
    assert sorted({r for _f, _l, r in findings(out)}) == [
        "structural-email", "structural-private-ip-10", "structural-private-ip-172", "structural-private-ip-192"]


def test_a_file_name_that_holds_a_finding_is_not_printed(lab):
    rc, out = refused(lab, {MAIL + ".txt": f"host {LAN10}\n"})
    assert rc != 0
    assert MAIL not in out and "jane.roe" not in out and "mail.corp-test" not in out


def test_commit_messages_are_read(lab):
    rc, out = refused(lab, {"a.txt": "clean\n"}, message=f"please write to {MAIL}")
    assert rc != 0 and "message line" in out and "structural-email" in out and MAIL not in out


def test_an_author_or_committer_address_that_is_not_noreply_is_refused_without_printing_it(lab):
    outside = at("jdoe", "mail.corp-test" + ".org")
    for who in ("AUTHOR", "COMMITTER"):
        env = dict(lab.env, **{f"GIT_{who}_EMAIL": outside})
        rc, out = refused(lab, {f"{who}.txt": "clean\n"}, branch=f"id-{who.lower()}", env=env)
        assert rc != 0 and "identity-not-noreply" in out, out
        assert outside not in out and "jdoe" not in out


def test_a_tracked_file_replaced_by_a_symlink_to_a_home_path_is_refused(lab):
    lab.commit({"link.txt": "plain\n"}, "tracked")
    lab.git("push", "-q", "origin", "main")
    lab.git("switch", "-q", "-c", "feat")
    (lab.path / "link.txt").unlink()
    os.symlink(HOME_PATH + "/x", lab.path / "link.txt")
    lab.git("add", "-A")
    lab.git("commit", "-q", "-m", "type change")
    rc, out = lab.push("feat")
    assert rc != 0 and "absolute-home-path" in out


def test_a_modified_file_is_read_not_only_a_new_one(lab):
    lab.commit({"m.txt": "one\n"}, "tracked")
    lab.git("push", "-q", "origin", "main")
    rc, out = refused(lab, {"m.txt": f"one\nhost {LAN10}\n"})
    assert rc != 0 and "structural-private-ip-10" in out


def test_a_value_added_and_removed_by_a_later_commit_is_still_caught(lab):
    lab.git("switch", "-q", "-c", "feat")
    lab.commit({"a.txt": f"host {LAN10}\n"}, "adds")
    lab.commit({"a.txt": "clean\n"}, "removes")
    rc, out = lab.push("feat")
    assert rc != 0 and "structural-private-ip-10" in out and "RED" in out


def test_a_leak_written_only_in_a_merge_resolution_is_caught(lab):
    lab.commit({"f.txt": "base\n"}, "tracked")
    lab.git("push", "-q", "origin", "main")
    lab.git("switch", "-q", "-c", "side")
    lab.commit({"f.txt": "side\n"}, "side")
    lab.git("switch", "-q", "main")
    lab.commit({"f.txt": "main\n"}, "main")
    assert lab.git("merge", "--no-commit", "side", check=False).returncode != 0
    lab.write({"f.txt": f"resolved {LAN192}\n"})
    lab.git("add", "-A")
    lab.git("commit", "-q", "-m", "merge")
    rc, out = lab.push("main")
    assert rc != 0 and re.search(r"RED\s+commit \w+: 2 parent\(s\)", out), out


def test_a_leak_in_the_second_commit_of_a_new_branch_is_caught_and_old_published_commits_are_not_rescanned(lab):
    lab.commit({"old.txt": f"host {LAN10}\n"}, "published long ago, before this check")
    lab.git("push", "-q", "origin", "main")
    lab.git("switch", "-q", "-c", "feat")
    lab.commit({"one.txt": "clean\n"}, "one")
    rc, out = lab.push("feat")
    assert rc == 0, out                                      # the old finding is on a remote ref: not this push's to judge
    lab.git("switch", "-q", "-c", "feat2")
    lab.commit({"one.txt": "clean\n"}, "one")
    lab.commit({"two.txt": f"host {LAN172}\n"}, "two")
    rc, out = lab.push("feat2")
    assert rc != 0 and "structural-private-ip-172" in out


# ---------------------------------------------------------------------- the rules: edges and shapes

def test_address_shape_edges(lab):
    bad = {"b1": dots("10", "0", "0", "1"), "b2": dots("10", "255", "255", "255"), "b3": dots("172", "16", "0", "1"),
           "b4": dots("172", "31", "255", "254"), "b5": dots("192", "168", "0", "1"), "b6": "ip" + dots("10", "1", "2", "3"),
           "b7": dots("10", "04", "3", "2"), "b8": "x-" + dots("10", "1", "2", "3") + ":80", "b9": dots("192", "168", "07", "9")}
    ok = {"o1": dots("172", "15", "255", "1"), "o2": dots("172", "32", "0", "1"), "o3": dots("10", "0", "0"),
          "o4": dots("10", "256", "1", "1"), "o5": dots("192", "169", "1", "1"), "o6": dots("11", "0", "0", "1"),
          "o7": dots("127", "0", "0", "1"), "o8": dots("100", "64", "0", "1"), "o9": dots("192", "0", "2", "1"),
          "o10": dots("1", "10", "2", "3"), "o11": dots("10", "1", "2", "3", "4"), "o12": dots("0", "0", "0", "0")}
    rc, out = refused(lab, {f"{k}.txt": f"host {v}\n" for k, v in {**bad, **ok}.items()})
    assert rc != 0
    assert sorted({f.removesuffix(".txt") for f, _l, _r in findings(out)}) == sorted(bad)


def test_legitimate_shapes_stay_clean(lab):
    lines = [at("git", "github.com") + ":org/repo.git", at("pkg", dots("1", "2", "3")), "uses: actions/checkout" + "@v4", "@types/node",
             at("me", "localhost"), at("logo", "2x.png"), at("noreply", "anthropic.com"), at("a", "users.noreply." + "github.com"),
             at("someone", "example.com"), at("x", "host.invalid"), at("x", "host.test"), at("deploy", "mqtt-broker.local"),
             "$USER" + "@mqtt-broker.local", at("A", "B.example.net")]
    rc, out = refused(lab, {"ok.txt": "\n".join(lines) + "\n"})
    assert rc == 0 and "RESULT: GREEN" in out, out


def test_address_shapes_that_are_findings(lab):
    bad = [MAIL, MAIL.upper(), "<" + MAIL + ">", at("a+tag", "corp-test.io"), at("first.last", "sub.corp-test.co.uk"),
           at("x", "mail.corp-test.org") + ".", at("Git-hub", "corp-test.org")]
    rc, out = refused(lab, {f"e{i}.txt": f"w {v}\n" for i, v in enumerate(bad)})
    assert rc != 0 and len({f for f, _l, _r in findings(out)}) == len(bad)


@pytest.mark.parametrize("secret", [
    "AKIA" + "ABCDEFGHIJKLMNOP", "ASIA" + "ABCDEFGHIJKLMNOP",
    "ghp_" + "a" * 36, "gho_" + "a" * 36, "ghu_" + "a" * 36, "ghs_" + "a" * 36, "ghr_" + "a" * 36,
    "github_pat_" + "A" * 30, "xoxb-" + "1234567890" + "ab", "AIza" + "A" * 35, "sk-" + "a" * 40, "sk-ant-" + "a" * 40,
    "eyJ" + "a" * 12 + ".eyJ" + "b" * 12 + "." + "c" * 12,
    "-----BEGIN RSA PRIVATE " + "KEY-----", "-----BEGIN PRIVATE " + "KEY-----",
    "C:" + "\\Use" + "rs\\jdoe\\work", "C:" + "\\\\Use" + "rs\\\\jdoe\\\\work",
])
def test_credential_and_path_shapes(lab, secret):
    rc, out = refused(lab, {"s.txt": f"v = {secret}\n"})
    assert rc != 0 and "RESULT: RED" in out
    assert secret not in out


# ---------------------------------------------------------------------- private files are never read; the gate still loads the public rules

def test_structural_only_reads_no_private_file_and_prints_no_part_of_one(lab):
    private = lab.tmp / "pv"
    private.mkdir()
    (private / "publish-vocabulary.tsv").write_text("zorb(" + "lax\tx\tbroken on purpose\tmade-up-broken\n")
    (private / "disclosure-denylist.tsv").write_text("(?i)zorblaxcorp\tZorblaxCorp\tmade up\tmade-up-term\n")
    env = dict(lab.env, COMPOSEIO_LEAKCHECK_PRIVATE=str(private))
    lab.git("switch", "-q", "-c", "feat")
    lab.commit({"a.txt": "ZorblaxCorp is a made-up term the private rules would catch\n"})
    rc, out = lab.push("feat", env=env)
    assert rc == 0, out
    assert "zorb(" not in out and "zorblaxcorp" not in out.lower().replace("zorblaxcorp is a made-up", "")
    assert "did NOT run" in out


def test_structural_only_refuses_a_private_dir(lab):
    p = lab.sh(lab.path, "python3", "-B", "tools/leakcheck.py", "commits", "--base", "HEAD", "--structural-only", "--private-dir", str(lab.tmp), check=False)
    assert p.returncode == 2 and "cannot be combined" in p.stderr, p.stdout + p.stderr


def test_a_range_of_no_commit_is_not_a_pass(lab):
    p = lab.sh(lab.path, "python3", "-B", "tools/leakcheck.py", "commits", "--structural-only", "--base", "HEAD", "--head", "HEAD", check=False)
    assert p.returncode != 0 and "no commit" in (p.stdout + p.stderr), p.stdout + p.stderr


def test_the_gate_loads_the_public_rules_in_every_mode(lab):
    pd = lab.tmp / "priv"
    pd.mkdir()
    r = load_module("_t_repo", REPO / "tests" / "_leakcheck_repo.py")
    (pd / "publish-vocabulary.tsv").write_text(r.VOCABULARY)
    (pd / "disclosure-denylist.tsv").write_text(r.DENYLIST)
    lab.git("switch", "-q", "-c", "feat")
    lab.commit({"a.txt": f"host {LAN10}\n"})
    for mode in (["commits", "--base", "main"], ["tree"], ["diff", "--base", "main"]):
        p = lab.sh(lab.path, "python3", "-B", "tools/leakcheck.py", *mode, "--private-dir", str(pd), check=False)
        assert p.returncode == 1 and "structural-private-ip-10" in p.stdout + p.stderr, (mode, p.stdout, p.stderr)


def test_the_public_rules_file_is_one_source_with_controls_that_travel(lab):
    lc = load_module("_t_leakcheck", REPO / "tools" / "leakcheck.py")
    rows = lc.public_rules()
    assert len(rows) >= 12 and len({r[3] for r in rows}) == len(rows)
    for pattern, control, _why, name in rows:
        assert re.search(pattern, control, re.IGNORECASE), name
    raw = (REPO / "tools" / "leakcheck_structural_rules.tsv").read_text().splitlines()
    for pattern, _control, _why, name in rows:
        assert not [ln for ln in raw if re.search(pattern, ln, re.IGNORECASE)], f"the rules file holds a hit of its own rule {name}"


def test_the_negative_control_plants_the_public_rules_too():
    nc = load_module("_t_nc", REPO / "tests" / "leakcheck" / "negative_control.py")
    r = load_module("_t_repo2", REPO / "tests" / "_leakcheck_repo.py")
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        pd = pathlib.Path(d)
        (pd / "publish-vocabulary.tsv").write_text(r.VOCABULARY)
        (pd / "disclosure-denylist.tsv").write_text(r.DENYLIST)
        names = {n for n, _c in nc.rules_of(nc.load_guard(), pd)}
    assert {"structural-email", "structural-private-ip-10", "structural-aws-key"} <= names


# ---------------------------------------------------------------------- pushes that add no commit

def test_a_branch_delete_passes_and_says_why(lab):
    lab.git("switch", "-q", "-c", "gone")
    lab.commit({"a.txt": "x\n"})
    assert lab.push("gone")[0] == 0
    rc, out = lab.push(":refs/heads/gone")
    assert rc == 0 and "nothing to check" in out and "delete" in out, out
    assert lab.remote_ref("refs/heads/gone") is None


def test_a_new_branch_or_tag_at_a_published_commit_passes_and_says_why(lab):
    lab.git("branch", "b2", "main")
    lab.git("tag", "light", "main")
    lab.git("tag", "-a", "-m", "note", "annot", "main")
    for ref in ("b2", "light", "annot"):
        rc, out = lab.push(ref)
        assert rc == 0 and "nothing to check" in out and "already on a remote ref" in out, (ref, out)
        assert lab.remote_ref(f"refs/{'heads' if ref == 'b2' else 'tags'}/{ref}")


def test_a_force_push_is_checked_when_the_remote_commit_is_known(lab):
    lab.commit({"a.txt": "ok\n"}, "second")
    lab.git("push", "-q", "origin", "main")
    lab.git("reset", "-q", "--hard", "HEAD~1")
    lab.commit({"a.txt": f"host {LAN10}\n"}, "rewritten")
    rc, out = lab.push("main", force=True)
    assert rc != 0 and "structural-private-ip-10" in out


def test_a_force_push_over_a_commit_this_clone_does_not_have_says_to_fetch_first(lab):
    (lab.tmp / "second").mkdir()
    other = Lab(lab.tmp / "second")  # its own remote; replace its origin with the first one
    other.git("remote", "set-url", "origin", str(lab.remote))
    other.commit({"o.txt": "another clone's commit\n"}, "theirs")
    other.git("push", "-q", "-f", "origin", "main")
    lab.commit({"a.txt": "mine\n"}, "mine")
    rc, out = lab.push("main", force=True)
    assert rc != 0 and "fetch" in out, out


# ---------------------------------------------------------------------- Gnomon's live check, chained

FAKE = ("import json, os, sys\n"
        "rec = os.environ.get('FAKE_RECORD') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'record.json')\n"
        "open(rec, 'w').write(json.dumps({'args': sys.argv[1:], 'stdin': sys.stdin.read()}))\n"
        "sys.exit(int(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'exit')).read().strip() or 0))\n")


INSTALLER = ("import os, sys\n"
             "here = os.path.dirname(os.path.abspath(__file__))\n"
             "if sys.argv[1:] != ['--where']:\n"
             "    sys.exit(64)\n"
             "code = int(open(os.path.join(here, 'where_exit')).read().strip() or 0)\n"
             "if code:\n"
             "    sys.stderr.write('no live script here\\n')\n"
             "    sys.exit(code)\n"
             "print(open(os.path.join(here, 'where_path')).read().strip())\n")


def fake_gnomon(root, code=0, live="tools", where_exit=0, installer=True):
    """A fake Gnomon root: its installer answers `--where` with the path of the fake live script, which sits in `root/<live>` (the
    default is not the place the script used to be looked for), or exits `where_exit`. -> the record the live script writes."""
    (root / "tools").mkdir(parents=True)
    script_dir = root / live
    script_dir.mkdir(parents=True, exist_ok=True)
    (script_dir / "pre_push_leak_check.py").write_text(FAKE)
    (script_dir / "exit").write_text(str(code))
    if installer:
        (root / "tools" / "install_pre_push.py").write_text(INSTALLER)
        (root / "tools" / "where_exit").write_text(str(where_exit))
        (root / "tools" / "where_path").write_text(str(script_dir / "pre_push_leak_check.py"))
    return script_dir / "record.json"


def test_both_checks_get_the_same_ref_lines_and_arguments(lab):
    root = lab.tmp / "gn"
    record = fake_gnomon(root)
    (lab.path / "tools" / "pre_push_leak_check.py").write_text("open('clone-copy-ran', 'w').write('x')\n")
    env = dict(lab.env, GNOMON_PROJECT_ROOT=str(root))
    lab.git("switch", "-q", "-c", "feat")
    sha = lab.commit({"a.txt": "clean\n"})
    rc, out = lab.push("feat", env=env)
    assert rc == 0, out
    got = json.loads(record.read_text())
    assert got["stdin"] == f"refs/heads/feat {sha} refs/heads/feat {ZEROS}\n"
    assert got["args"] == ["origin", str(lab.remote)]
    assert "RESULT: GREEN" in out and "Gnomon" in out
    assert not (lab.path / "clone-copy-ran").exists(), "a clone's own copy of Gnomon's script must never run"


def test_a_refusal_by_gnomons_check_stops_the_push(lab):
    record = fake_gnomon(lab.tmp / "gn", code=1)
    env = dict(lab.env, GNOMON_PROJECT_ROOT=str(lab.tmp / "gn"))
    lab.git("switch", "-q", "-c", "feat")
    lab.commit({"a.txt": "clean\n"})
    rc, out = lab.push("feat", env=env)
    assert rc != 0 and record.is_file() and lab.remote_ref("refs/heads/feat") is None


def test_both_run_when_the_first_refuses(lab):
    record = fake_gnomon(lab.tmp / "gn")
    env = dict(lab.env, GNOMON_PROJECT_ROOT=str(lab.tmp / "gn"))
    lab.git("switch", "-q", "-c", "feat")
    lab.commit({"a.txt": f"host {LAN10}\n"})
    rc, out = lab.push("feat", env=env)
    assert rc != 0 and "structural-private-ip-10" in out and record.is_file()


def test_the_live_script_is_the_path_the_installer_prints_not_a_guessed_one(lab):
    root = lab.tmp / "gn"
    record = fake_gnomon(root, live="elsewhere/live")
    assert not (root / "tools" / "pre_push_leak_check.py").exists()
    env = dict(lab.env, GNOMON_PROJECT_ROOT=str(root))
    lab.git("switch", "-q", "-c", "feat")
    sha = lab.commit({"a.txt": "clean\n"})
    rc, out = lab.push("feat", env=env)
    assert rc == 0, out
    assert json.loads(record.read_text())["stdin"] == f"refs/heads/feat {sha} refs/heads/feat {ZEROS}\n"
    assert "Gnomon's pre-push leak check ran and passed" in out and "Gnomon's pre-push leak check did NOT run" not in out


def test_an_installer_that_exits_2_means_the_check_did_not_run_and_the_push_goes_on(lab):
    root = lab.tmp / "gn"
    record = fake_gnomon(root, where_exit=2)
    assert (root / "tools" / "pre_push_leak_check.py").is_file()
    env = dict(lab.env, GNOMON_PROJECT_ROOT=str(root))
    lab.git("switch", "-q", "-c", "feat")
    lab.commit({"a.txt": "clean\n"})
    rc, out = lab.push("feat", env=env)
    assert rc == 0, out
    assert not record.exists(), "a script the installer did not name must not run"
    lines = [ln for ln in out.splitlines() if "Gnomon" in ln and "did NOT run" in ln]
    assert len(lines) == 1 and str(root) not in out and "RESULT: GREEN" in out


def test_a_missing_installer_means_the_check_did_not_run_and_the_push_goes_on(lab):
    root = lab.tmp / "gn"
    record = fake_gnomon(root, installer=False)
    env = dict(lab.env, GNOMON_PROJECT_ROOT=str(root))
    lab.git("switch", "-q", "-c", "feat")
    lab.commit({"a.txt": "clean\n"})
    rc, out = lab.push("feat", env=env)
    assert rc == 0, out
    assert not record.exists()
    lines = [ln for ln in out.splitlines() if "Gnomon" in ln and "did NOT run" in ln]
    assert len(lines) == 1 and str(root) not in out


def test_a_path_that_does_not_exist_is_not_run_and_is_not_printed(lab):
    root = lab.tmp / "gn"
    fake_gnomon(root)
    (root / "tools" / "where_path").write_text(str(root / "gone" / "x.py"))
    env = dict(lab.env, GNOMON_PROJECT_ROOT=str(root))
    lab.git("switch", "-q", "-c", "feat")
    lab.commit({"a.txt": "clean\n"})
    rc, out = lab.push("feat", env=env)
    assert rc == 0 and "did NOT run" in out and str(root) not in out


def test_gnomon_not_found_is_one_loud_line_and_not_a_failure(lab):
    lab.git("switch", "-q", "-c", "feat")
    lab.commit({"a.txt": "clean\n"})
    rc, out = lab.push("feat")
    assert rc == 0, out
    assert len([ln for ln in out.splitlines() if "Gnomon" in ln and "did NOT run" in ln]) == 1


def test_a_root_without_the_script_is_not_found_either(lab):
    env = dict(lab.env, GNOMON_PROJECT_ROOT=str(lab.tmp / "nowhere"))
    lab.git("switch", "-q", "-c", "feat")
    lab.commit({"a.txt": "clean\n"})
    rc, out = lab.push("feat", env=env)
    assert rc == 0 and "Gnomon" in out and "did NOT run" in out


def test_the_default_root_is_found_under_home(lab):
    record = fake_gnomon(lab.tmp / "home" / "gnomon")
    lab.git("switch", "-q", "-c", "feat")
    lab.commit({"a.txt": "clean\n"})
    rc, out = lab.push("feat")
    assert rc == 0 and record.is_file(), out


def test_the_docs_say_how_to_check_the_hook_is_armed_and_what_the_gnomon_resolver_says():
    text = (REPO / "docs" / "leakcheck" / "PRE-PUSH.md").read_text()
    for needle in ("git config core.hooksPath", "test -x .githooks/pre-push", "GNOMON_PROJECT_ROOT", "install_pre_push.py --where", "--verify",
                   "--structural-only", "NOT run"):
        assert needle in text, needle
    assert not (REPO / "tools" / "dev" / "setup-hooks.sh").exists()


# ---------------------------------------------------------------------- the public exceptions file of the structural rules

LOCK = "services/node-red-composeio/package-lock.json"
EXCEPTIONS_FILE = "tools/leakcheck_structural_exceptions.tsv"
DEPRECATION = '      "deprecated": "this package moved; ask ' + MAIL + ' for the new name",\n'


def blob_id(lab, data):
    return lab.sh(lab.path, "git", "hash-object", "--stdin", stdin=data).stdout.strip()


def except_entry(lab, path, data, reason="made up reason for a test"):
    """Write one row (exact path, blob id, reason) into the scratch copy of the public exceptions file."""
    target = lab.path / EXCEPTIONS_FILE
    old = target.read_text() if target.is_file() else ""
    target.write_text(old + f"{path}\t{blob_id(lab, data)}\t{reason}\n")


def test_an_exempted_blob_at_its_exact_path_passes_and_says_so(lab):
    except_entry(lab, LOCK, DEPRECATION)
    rc, out = refused(lab, {LOCK: DEPRECATION})
    assert rc == 0 and "RESULT: GREEN" in out, out
    assert "exception used" in out
    assert MAIL not in out and "jane.roe" not in out


def test_the_same_line_in_a_different_file_is_refused(lab):
    except_entry(lab, LOCK, DEPRECATION)
    rc, out = refused(lab, {"services/other/package-lock.json": DEPRECATION})
    assert rc != 0 and "structural-email" in out and "RESULT: RED" in out, out


def test_a_changed_file_has_a_new_blob_and_its_address_is_refused(lab):
    except_entry(lab, LOCK, DEPRECATION)
    rc, out = refused(lab, {LOCK: DEPRECATION + DEPRECATION.replace("moved", "was renamed")})
    assert rc != 0 and "structural-email" in out and "RESULT: RED" in out, out


@pytest.mark.parametrize("path", ["README.md", "a/package-lock.json", "tools/x.json"])
def test_a_deprecated_line_is_no_longer_skipped_by_its_shape(lab, path):
    rc, out = refused(lab, {path: DEPRECATION})
    assert rc != 0 and "structural-email" in out and "RESULT: RED" in out, out
    rows = lab.path / "tools" / "leakcheck_structural_rules.tsv"
    assert "deprecated" not in rows.read_text()


def test_an_exempted_blob_is_still_read_by_the_rules_that_are_not_structural(lab):
    data = DEPRECATION + "root " + HOME_PATH + "/x\n"
    except_entry(lab, LOCK, data)
    rc, out = refused(lab, {LOCK: data})
    assert rc != 0 and "absolute-home-path" in out and "structural-email" not in out, out


def test_a_malformed_row_in_the_exceptions_file_refuses_and_prints_no_row(lab):
    (lab.path / EXCEPTIONS_FILE).write_text("one field only\n")
    rc, out = refused(lab, {"a.txt": "x\n"})
    assert rc != 0 and "one field only" not in out and "exceptions" in out, out


def test_the_shipped_exceptions_file_holds_one_row_for_the_lockfile_and_its_path_exists():
    rows = [ln.split("\t") for ln in (REPO / EXCEPTIONS_FILE).read_text().splitlines() if ln.strip() and not ln.startswith("#")]
    assert [r[0] for r in rows] == [LOCK] and len(rows[0]) == 3
    assert re.fullmatch(r"[0-9a-f]{40}", rows[0][1]) and rows[0][2] == "third-party npm deprecation notice; not our address"
    assert (REPO / LOCK).is_file()


def test_the_gate_applies_the_public_exceptions_in_every_mode(lab):
    pd = lab.tmp / "priv"
    pd.mkdir()
    r = load_module("_t_repo3", REPO / "tests" / "_leakcheck_repo.py")
    (pd / "publish-vocabulary.tsv").write_text(r.VOCABULARY)
    (pd / "disclosure-denylist.tsv").write_text(r.DENYLIST)
    except_entry(lab, LOCK, DEPRECATION)
    lab.git("switch", "-q", "-c", "feat")
    lab.commit({LOCK: DEPRECATION})
    p = lab.sh(lab.path, "python3", "-B", "tools/leakcheck.py", "tree", "--private-dir", str(pd), check=False)
    assert "structural-email" not in p.stdout + p.stderr, (p.stdout, p.stderr)


# ---------------------------------------------------------------------- round 3: published means on THIS remote; tags; the survivors

def add_internal(lab, name="internal"):
    """A second bare remote, with its own remote-tracking refs in the work clone: the private mirror of a public one."""
    bare = lab.tmp / f"{name}.git"
    lab.sh(lab.tmp, "git", "init", "-q", "--bare", str(bare))
    lab.git("remote", "add", name, str(bare))
    return bare


def hooked_push(lab, target, *refspec):
    p = lab.git("-c", "core.hooksPath=.githooks", "push", target, *refspec, check=False)
    return p.returncode, p.stdout + p.stderr


def test_a_commit_that_is_only_on_another_remote_is_still_scanned_for_this_push(lab):
    add_internal(lab)
    lab.git("switch", "-q", "-c", "leaky")
    lab.commit({"a.txt": f"host {LAN10}\n"}, "only on the internal remote")
    lab.git("push", "-q", "internal", "leaky")            # no hook in this repository's own config: it lands unread
    assert lab.git("rev-parse", "--verify", "-q", "refs/remotes/internal/leaky").stdout.strip()
    rc, out = hooked_push(lab, "origin", "leaky:refs/heads/leaky")
    assert rc != 0 and "structural-private-ip-10" in out and "already on a remote" not in out, out
    assert lab.remote_ref("refs/heads/leaky") is None


def test_a_commit_already_on_the_remote_pushed_to_is_not_scanned_again_by_name_or_by_address(lab):
    add_internal(lab)
    lab.git("switch", "-q", "-c", "old")
    lab.commit({"a.txt": f"host {LAN10}\n"}, "published long ago")
    lab.git("push", "-q", "origin", "old")
    rc, out = hooked_push(lab, "origin", "old:refs/heads/again")
    assert rc == 0 and "nothing to check" in out, out
    rc, out = hooked_push(lab, str(lab.remote), "old:refs/heads/by-address")
    assert rc == 0 and "nothing to check" in out, out


def test_a_push_by_address_scans_what_only_another_remote_holds(lab):
    add_internal(lab)
    lab.git("switch", "-q", "-c", "leaky")
    lab.commit({"a.txt": f"host {LAN172}\n"}, "only on the internal remote")
    lab.git("push", "-q", "internal", "leaky")
    rc, out = hooked_push(lab, str(lab.remote), "leaky:refs/heads/leaky")
    assert rc != 0 and "structural-private-ip-172" in out, out
    assert lab.remote_ref("refs/heads/leaky") is None


def test_a_push_to_an_address_that_no_remote_names_does_not_trust_any_remote_ref(lab):
    other = lab.tmp / "elsewhere.git"
    lab.sh(lab.tmp, "git", "init", "-q", "--bare", str(other))
    lab.git("switch", "-q", "-c", "leaky")
    lab.commit({"a.txt": f"host {LAN10}\n"}, "on origin only")
    lab.git("push", "-q", "origin", "leaky")
    rc, out = hooked_push(lab, str(other), "leaky:refs/heads/leaky")
    assert rc != 0 and "structural-private-ip-10" in out, out


def tag_lab(lab, name, message, email=NOREPLY, target="HEAD"):
    env = dict(lab.env, GIT_COMMITTER_EMAIL=email, GIT_AUTHOR_EMAIL=email)
    lab.git("tag", "-a", "-m", message, name, target, env=env)


def test_an_annotated_tag_message_is_read_even_at_a_published_commit(lab):
    tag_lab(lab, "v1", f"notes for {MAIL}")
    rc, out = lab.push("refs/tags/v1")
    assert rc != 0 and "tag" in out and "structural-email" in out, out
    assert lab.remote_ref("refs/tags/v1") is None
    assert MAIL not in out and "jane.roe" not in out


def test_an_annotated_tag_message_line_is_read_for_a_second_rule(lab):
    tag_lab(lab, "v2", f"first line is fine\nhost {LAN192}\n")
    rc, out = lab.push("refs/tags/v2")
    assert rc != 0 and "structural-private-ip-192" in out and LAN192 not in out, out


def test_a_tagger_address_that_is_not_noreply_is_refused_without_printing_it(lab):
    tag_lab(lab, "v3", "a clean message", email=MAIL)
    rc, out = lab.push("refs/tags/v3")
    assert rc != 0 and "tagger" in out and "identity-not-noreply" in out, out
    assert lab.remote_ref("refs/tags/v3") is None
    assert MAIL not in out and "jane.roe" not in out


def test_a_clean_annotated_tag_at_a_published_commit_passes_and_is_pushed(lab):
    tag_lab(lab, "v4", "release notes, nothing private")
    rc, out = lab.push("refs/tags/v4")
    assert rc == 0, out
    assert lab.remote_ref("refs/tags/v4")


def test_a_tag_of_a_tag_is_read_through_both_objects(lab):
    tag_lab(lab, "inner", "clean inner")
    inner = lab.git("rev-parse", "inner").stdout.strip()
    lab.git("tag", "-a", "-m", f"outer holds {MAIL}", "outer", inner, env=lab.env)
    rc, out = lab.push("refs/tags/outer")
    assert rc != 0 and "structural-email" in out, out


def test_a_lightweight_tag_at_a_published_commit_still_says_nothing_to_check(lab):
    lab.git("tag", "light", "HEAD")
    rc, out = lab.push("refs/tags/light")
    assert rc == 0 and "nothing to check" in out, out


def test_a_leaky_second_ref_of_one_push_is_refused(lab):
    for name, content in (("clean", "fine\n"), ("leaky", f"host {LAN10}\n")):
        lab.git("switch", "-q", "-c", name, "main")
        lab.commit({f"{name}.txt": content}, name)
    rc, out = lab.push("clean:refs/heads/clean", "leaky:refs/heads/leaky")
    assert rc != 0 and "structural-private-ip-10" in out, out
    rc, out = lab.push("leaky:refs/heads/leaky2", "clean:refs/heads/clean2")
    assert rc != 0 and "structural-private-ip-10" in out, out


def test_a_blob_that_an_unscoped_path_also_needs_is_read_by_every_rule(lab):
    except_entry(lab, LOCK, DEPRECATION)
    rc, out = refused(lab, {LOCK: DEPRECATION, "docs/notes.txt": DEPRECATION})
    assert rc != 0 and "RESULT: RED" in out and "structural-email" in out, out
    assert "exception used" not in out, "the blob was read in full for the other path: the exception must not be reported as used\n" + out


def test_the_shipped_exception_row_is_the_blob_of_the_real_lockfile():
    import hashlib
    rows = [ln.split("\t") for ln in (REPO / EXCEPTIONS_FILE).read_text().splitlines() if ln.strip() and not ln.startswith("#")]
    data = (REPO / LOCK).read_bytes()
    assert rows[0][1] == hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest(), "the lockfile changed: its exception row must be re-read by a person"


def test_an_edit_of_the_guard_is_red_by_design_and_the_docs_say_what_a_builder_does(lab):
    guard = (lab.path / "tools" / "disclosure_guard.py")
    rc, out = refused(lab, {"tools/disclosure_guard.py": guard.read_text() + "\n# a comment\n"})
    assert rc != 0 and "absolute-home-path" in out and "disclosure_guard.py" in out, out
    text = (REPO / "docs" / "leakcheck" / "PRE-PUSH.md").read_text()
    for needle in ("What a builder sees when `tools/disclosure_guard.py` changes", "cannot clear it locally", "HoP", "git-expert"):
        assert needle in text, needle
