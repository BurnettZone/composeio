"""Only a GitHub noreply address may author or commit a published commit: the rule `identity-not-noreply` of tools/leakcheck.py.

Every commit that `leakcheck.py commits` or `leakcheck.py diff` judges has its author address and its committer address checked; the
one other address that passes is GitHub's own merge committer on a commit with two or more parents. `tree` judges no commit.
Each case runs the tool as the queue does, in a process of its own, over a scratch repository of made-up commits. The addresses are
made up and built in parts, so no file holds an address that a rule would find; the vocabulary of the scratch run lists none of them
as an identity of its own, so a red result here comes from this rule alone.
"""
from __future__ import annotations

import importlib.util
import pathlib
import subprocess
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("_composeio_leakcheck_repo", HERE / "_leakcheck_repo.py")
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)

RULE = "identity-not-noreply"
DOMAIN = R.NOREPLY_DOMAIN
OUTSIDE = "@".join(("someone", "outside-company.example"))
OTHER = b"o"


def who(address):
    return (OTHER, address.encode())


def judged(tmp_path, mode, **how):
    """-> the result of `mode` over one commit (a child of the clean base) written with `how` (author, committer)."""
    s = R.Scratch(tmp_path)
    head = s.commit({**s.clean, b"f": b"c\n"}, [s.base], **how)
    return R.run_tool(mode, s, s.base, head)


def rules(res):
    return [(w, r) for _c, w, r in res.findings if r == RULE]


@pytest.mark.parametrize("mode", ["commits", "diff"])
def test_an_outside_author_address_is_a_finding_naming_the_header(tmp_path, mode):
    res = judged(tmp_path, mode, author=who(OUTSIDE))
    assert res.rc == 1 and res.result == "red", res.out
    found = rules(res)
    assert len(found) == 1 and "author address" in found[0][0], found
    assert "committer address" not in found[0][0]


@pytest.mark.parametrize("mode", ["commits", "diff"])
def test_an_outside_committer_address_alone_is_a_finding_naming_the_header(tmp_path, mode):
    res = judged(tmp_path, mode, committer=who(OUTSIDE))
    assert res.rc == 1 and res.result == "red", res.out
    found = rules(res)
    assert len(found) == 1 and "committer address" in found[0][0], found


def test_both_outside_make_two_findings(tmp_path):
    res = judged(tmp_path, "commits", author=who(OUTSIDE), committer=who(OUTSIDE))
    assert [w.split(" ")[0] for w, _r in rules(res)] == ["author", "committer"], res.findings


@pytest.mark.parametrize("mode", ["commits", "diff"])
def test_a_noreply_author_and_committer_pass(tmp_path, mode):
    res = judged(tmp_path, mode, author=who("1+a@" + DOMAIN), committer=who("b@" + DOMAIN))
    assert res.rc == 0 and res.result == "green", res.out
    assert not rules(res)


def test_the_domain_is_compared_without_regard_to_case(tmp_path):
    res = judged(tmp_path, "commits", author=who("a@" + DOMAIN.upper()), committer=who("A@" + DOMAIN.title()))
    assert res.rc == 0 and res.result == "green", res.out


def test_the_address_is_never_printed_nor_reported_only_the_length_of_its_domain_part(tmp_path):
    res = judged(tmp_path, "commits", author=who(OUTSIDE))
    assert not res.shows(OUTSIDE, "outside-company", "someone"), res.out
    assert f"its domain part is {len('outside-company.example')} characters" in res.out, res.out


def _merge(s, **how):
    side = s.commit({**s.clean, b"f": b"c\n"}, [s.base])
    return s.commit({**s.clean, b"f": b"c\n"}, [s.base, side], **how)


GITHUB = (b"GitHub", R.GITHUB_ADDRESS.encode())


def test_githubs_own_merge_committer_passes_on_a_commit_with_two_parents(tmp_path):
    s = R.Scratch(tmp_path)
    res = R.run_tool("commits", s, s.base, _merge(s, committer=GITHUB))
    assert res.rc == 0 and res.result == "green", res.out
    assert not rules(res)


def test_githubs_own_merge_committer_in_capitals_passes_on_a_merge(tmp_path):
    s = R.Scratch(tmp_path)
    res = R.run_tool("commits", s, s.base, _merge(s, committer=(b"GitHub", R.GITHUB_ADDRESS.upper().encode())))
    assert not rules(res), res.out


WIDER = {
    "on a commit with one parent": None,
    "as the author of a merge": dict(author=GITHUB),
    "with another name": dict(committer=(b"GitHub Inc", GITHUB[1])),
}


@pytest.mark.parametrize("name", sorted(WIDER))
def test_nothing_wider_than_githubs_merge_committer_passes(tmp_path, name):
    s = R.Scratch(tmp_path)
    if WIDER[name] is None:
        head = s.commit({**s.clean, b"f": b"c\n"}, [s.base], committer=GITHUB)
    else:
        head = _merge(s, **WIDER[name])
    res = R.run_tool("commits", s, s.base, head)
    assert res.rc == 1 and res.result == "red", res.out
    assert rules(res), res.findings


LOOKALIKES = {
    "no @": "someone.users.noreply.github.com",
    "an empty address": "",
    "an empty local part": "@".join(("", DOMAIN)),      # in parts: no file holds an address that a rule would find
    "a longer domain": "@".join(("a", DOMAIN + ".example.org")),
    "a domain that ends in the wrong word": "@".join(("a", "users.noreply." + "github.co")),
    "a domain that holds the name before it": "@".join(("a", "x" + DOMAIN)),
    "the noreply host without users": "@".join(("a", "noreply." + "github.com")),
    "a space after the address": "@".join(("a", DOMAIN)) + " ",
}


@pytest.mark.parametrize("name", sorted(LOOKALIKES))
def test_a_lookalike_or_malformed_address_fails(tmp_path, name):
    res = judged(tmp_path, "commits", author=who(LOOKALIKES[name]))
    assert res.rc == 1 and res.result == "red", res.out
    assert rules(res), res.findings


def test_the_tree_mode_judges_no_commit_and_is_unchanged(tmp_path):
    s = R.Scratch(tmp_path)
    head = s.commit({**s.clean, b"f": b"c\n"}, [s.base], author=who(OUTSIDE), committer=who(OUTSIDE))
    cmd = [sys.executable, "-I", str(R.LEAKCHECK), "tree", "--repo", str(s.path), "--rev", head, "--private-dir", str(R.private_dir(s.tmp))]
    p = subprocess.run(cmd, capture_output=True, env=s.env, timeout=300)
    out = (p.stdout + p.stderr).decode("utf-8", errors="replace")
    assert p.returncode == 0 and "identity" not in out, out


def _raw(s, *headers):
    """A commit object with exactly the identity headers given (none, or one without an address), on top of the clean base."""
    raw = b"tree " + s.tree({**s.clean, b"f": b"c\n"}) + b"\nparent " + s.base.encode() + b"\n" + b"".join(h + b"\n" for h in headers) + b"\nclean message\n"
    return s.git("hash-object", "-t", "commit", "-w", "--stdin", "--literally", data=raw)


HEADERS = {
    "no committer header": (b"author a <" + R.NOREPLY.encode() + b"> 1700000000 +0000",),
    "no author header": (b"committer a <" + R.NOREPLY.encode() + b"> 1700000000 +0000",),
    "an author that has no address in angle brackets": (b"author a 1700000000 +0000", b"committer a <" + R.NOREPLY.encode() + b"> 1700000000 +0000"),
}


@pytest.mark.parametrize("name", sorted(HEADERS))
def test_a_missing_or_unreadable_identity_header_is_never_green(tmp_path, name):
    """The shared scan refuses such a commit before this rule sees it; the rule's own answer for it (a finding) is the second wall."""
    s = R.Scratch(tmp_path)
    res = R.run_tool("commits", s, s.base, _raw(s, *HEADERS[name]))
    assert res.rc == 1 and res.result in ("red", "refused"), res.out
    assert "RESULT: GREEN" not in res.out, res.out


def _tool():
    spec = importlib.util.spec_from_file_location("_leakcheck_noreply_under_test", R.LEAKCHECK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GOOD = "author a <" + R.NOREPLY + "> 1700000000 +0000\ncommitter a <" + R.NOREPLY + "> 1700000000 +0000\n\nmessage\n"


REPORTED = {"author": R.NOREPLY, "committer": R.NOREPLY}


def test_the_rule_itself_answers_for_a_header_that_is_missing_or_has_no_address():
    lc = _tool()
    assert lc.identity_findings(GOOD, 1, REPORTED) == []
    for raw in (GOOD.split("\n", 1)[0] + "\n\nm\n", GOOD.split("\n", 1)[1], GOOD.replace("a <" + R.NOREPLY + ">", "a", 1)):
        found = lc.identity_findings(raw, 1, REPORTED)
        assert [r for r, _w in found] == ["identity-malformed"], (raw, found)


def test_a_header_in_the_message_is_not_an_identity():
    lc = _tool()
    assert lc.identity_findings(GOOD + "author a <" + OUTSIDE + "> 1 +0000\n", 1, REPORTED) == []


def test_the_address_that_git_reports_must_pass_as_well():
    lc = _tool()
    for header in ("author", "committer"):
        found = lc.identity_findings(GOOD, 1, {**REPORTED, header: OUTSIDE})
        assert [r for r, _w in found] == ["identity-not-noreply"] and found[0][1].startswith(header), found
        assert OUTSIDE not in found[0][1] and "outside-company" not in found[0][1]
    assert lc.identity_findings(GOOD, 1, {}) != []        # nothing reported by git: never a pass


def test_the_address_in_the_header_must_pass_as_well_as_the_one_git_reports():
    lc = _tool()
    raw = GOOD.replace(R.NOREPLY, OUTSIDE, 1)
    found = lc.identity_findings(raw, 1, REPORTED)
    assert [r for r, _w in found] == ["identity-not-noreply"] and found[0][1].startswith("author"), found


def test_every_header_line_is_judged_not_only_the_first_of_a_kind():
    lc = _tool()
    for header in ("author", "committer"):
        raw = GOOD.replace("\n\n", f"\n{header} a <{OUTSIDE}> 1700000000 +0000\n\n", 1)
        found = lc.identity_findings(raw, 1, REPORTED)
        assert [r for r, _w in found] == ["identity-not-noreply"] and found[0][1].startswith(header), (header, found)


def test_git_itself_is_asked_for_the_address_of_each_header(tmp_path):
    lc = _tool()
    s = R.Scratch(tmp_path)
    head = s.commit({**s.clean, b"f": b"c\n"}, [s.base], author=who(OUTSIDE), committer=who("b@" + DOMAIN))
    assert lc.git_reported(s.path, head) == {"author": OUTSIDE, "committer": "b@" + DOMAIN}


# the review's repro: a name that holds an address in angle brackets, before the real address in angle brackets
SMUGGLED = {
    "a name that holds an address in angle brackets": "a<" + OUTSIDE + "> <" + R.NOREPLY + ">",
    "two pairs of angle brackets": "a <" + OUTSIDE + "> <" + R.NOREPLY + ">",
    "a name that holds a closing bracket": "a> <" + R.NOREPLY + ">",
    "a name that holds an opening bracket": "a< <" + R.NOREPLY + ">",
    "the brackets the wrong way round": "a >" + R.NOREPLY + "<",
}


@pytest.mark.parametrize("header", ["author", "committer"])
@pytest.mark.parametrize("name", sorted(SMUGGLED))
def test_an_identity_that_holds_more_than_one_pair_of_brackets_is_malformed(tmp_path, header, name):
    s = R.Scratch(tmp_path)
    good = b"a <" + R.NOREPLY.encode() + b"> 1700000000 +0000"
    line = SMUGGLED[name].encode() + b" 1700000000 +0000"
    pair = (b"author " + (line if header == "author" else good), b"committer " + (line if header == "committer" else good))
    res = R.run_tool("commits", s, s.base, _raw(s, *pair))
    assert res.rc == 1 and res.result in ("red", "refused"), res.out
    assert "RESULT: GREEN" not in res.out, res.out
    assert not res.shows(OUTSIDE, "outside-company"), res.out


@pytest.mark.parametrize("header", ["author", "committer"])
def test_the_reviews_repro_is_red_with_the_rule_identity_malformed(tmp_path, header):
    s = R.Scratch(tmp_path)
    smuggled = b"a<" + OUTSIDE.encode() + b"> <" + R.NOREPLY.encode() + b"> 1700000000 +0000"
    good = b"a <" + R.NOREPLY.encode() + b"> 1700000000 +0000"
    pair = {"author": (b"author " + smuggled, b"committer " + good), "committer": (b"author " + good, b"committer " + smuggled)}[header]
    res = R.run_tool("commits", s, s.base, _raw(s, *pair))
    found = [(w, r) for _c, w, r in res.findings if r == "identity-malformed"]
    assert res.rc == 1 and res.result == "red" and len(found) == 1 and found[0][0].startswith(header), (res.out, res.findings)
    assert not res.shows(OUTSIDE, "outside-company"), res.out


def test_an_address_with_a_second_at_fails(tmp_path):
    res = judged(tmp_path, "commits", author=who("@".join(("evil", "outside-company.example", DOMAIN))))
    assert res.rc == 1 and res.result == "red" and len(rules(res)) == 1, res.out
