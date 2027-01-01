# Publishing to the public ComposeIO repository

Every push to `BurnettZone/composeio` passes all five release gates below before it is pushed. Each gate is judged by its
**exit code**, not by its printed summary: a summary can read green while the process exits non-zero. Record every
gate's exit code in the push's report. A gate that could not run (exit 2) is a failure, never a pass.

In the commands below, `BASE` is the branch the push lands on (normally `origin/main`), and `HEAD` is the commit being
pushed. `PRIVATE_DIR` is the directory that holds the private vocabulary (`publish-vocabulary.tsv`,
`disclosure-denylist.tsv`). That directory is never in this repository.

## The five gates

| # | gate | command | pass |
|---|---|---|---|
| 1 | candidate review | An independent review of `BASE..HEAD`, run on a **different model** than the one that wrote the change. It writes a report with a verdict. | The verdict is PASS (record it as exit 0). FAIL, or no report, is a failure (record it as exit 1). |
| 2 | cleanup | `python3 -I tools/cleanup_check.py --base BASE --head HEAD --scope <the globs the brief declares>` | exit 0 |
| 3 | private-term scan | Two commands, both must pass: `python3 -I tools/leakcheck.py diff --base BASE --head HEAD --pr-text <file holding the PR title, a blank line, and the body> --private-dir PRIVATE_DIR`, then `python3 -I tools/leakcheck.py commits --base BASE --head HEAD --private-dir PRIVATE_DIR` | exit 0 from each, with `RESULT: GREEN`. The first scans the net difference of the range (each added or changed file, whole), every commit object in it, and the PR title and body. The second scans each commit by itself (see "Every commit is read" below). |
| 4 | secret scan | `python3 -I tools/ci_gitleaks.py --tree .` | exit 0 (pinned gitleaks 8.30.1, sha256-checked, built-in rules) |
| 5 | history scan | `python3 -I tools/ci_gitleaks.py --tree . --history-base BASE --require-history` | exit 0. The run scans every commit in `BASE..HEAD` (with `-m`), so a secret added and then removed is still caught. |

Where the gates run besides by hand:

- **Hosted CI** (`ci.yml`) runs gates 4 and 5 (gitleaks over the tree and the PR's commits). It also runs the
  negative control with a **synthetic** vocabulary of made-up terms. That proves the mechanism fires, but CI never
  runs gate 3 with the real vocabulary.
- **The merge queue** (GitHub's own; `merge-queue.yml` on the `merge_group` event) runs gate 3 with the **real**
  vocabulary over the commit that would land, its merge commit's message included, and over each commit that the
  merge publishes (both commands of gate 3), plus main's copy of gitleaks and the real-vocabulary negative control. These run only on the self-hosted runner that holds the vocabulary, and
  always from main's copies of the tools, never the PR's (`docs/leakcheck/RUNNER.md`). They do not run when a PR is
  opened, so a PR's own checks being green says nothing about private terms. The branch rules require one check,
  `merge-gate`, which is green on a merge group only when the leak check succeeded there. It also needs the test jobs
  `suite`, `composebus-pythons`, `render`, `python`, `plugins`, `limits` and `macos`, on the PR and on the merge group (the workflow's header says what each runs).

Neither replaces running all five gates by hand before the push.

### Every commit is read, whole files and whole commit objects

The queue lands a pull request as a merge commit, so each commit of the pull request becomes public. A term that one
commit adds and a later commit removes is not in the net difference, and once it has landed it cannot be taken back.
`leakcheck.py commits` therefore reads every commit that is reachable from `HEAD` and not from `BASE`:

- against each of its parents, every entry the commit adds or changes: its path, and the **whole new file** behind it,
  not only the lines that changed. A merge commit is read against each parent, so text written while merging is read.
  A commit with no parent is read whole. No patch is parsed: the entries come from `git diff-tree --raw -z`, the two
  trees' own listings must agree with it, and each file is read by its object id;
- the whole commit object: every header (author and committer names and addresses, a merged tag's text, a signature's
  comment lines and the bytes its base64 holds, the `encoding` header and headers git does not know) and the message,
  decoded by the commit's own `encoding` and also without it. Of a signature that is proven to be one, the reading leaves out
  only the random material that its structure proves, at the exact length of its kind (the signature value, hash prefix, salt,
  times, flags, key ids and fingerprints); SCAN.md has the whole list, and what is not left out is read;
- annotated tags that point into the range.

`leakcheck.py diff` reads the difference between the merge base and `HEAD` the same way (whole new files), the same
commit objects, and the PR's text. The reading and the matching are the shared publication scan
(`tools/publication_scan.py`, `tools/publication_read.py`); `docs/leakcheck/SCAN.md` says what it reads, what it
refuses and what it does not read. `leakcheck.py` adds what is this project's: where the terms are, PUBLISH-EXCLUDE,
and the points below.

A finding names the commit, the parent it was read against, the rule, and the place: `path #N <path>:<line>` (with the
reading in brackets when it is not plain text: `(as utf-16)`, `(zip member 1)`, `(joined with the next line)`), a header
or a message line of the commit, or a line of the PR's text. It never prints the matched text. A path that itself
matches a rule, or lies under a PUBLISH-EXCLUDE entry, is printed as stars with its number; any other path is printed
with plain characters only, so no file name can put a line of its own into the job's log.

It refuses, with exit 1 and a line that says `REFUSED`, when it cannot vouch for the whole range: a shallow or partial
clone, a grafts file, a commit, tree or file that cannot be read, a range with no commit or with more than 200, an
entry named `.`, `..` or with an empty part, a file whose format it cannot read (see SCAN.md), an encoding Python does
not know, a git or a scan that does not answer in time (`COMPOSEIO_LEAKCHECK_GIT_SECONDS`, default 120;
`COMPOSEIO_LEAKCHECK_SCAN_SECONDS`, default 600), a count of commits that differs from `git rev-list --count`.
A run with findings is `RED`; when it also could not read something, each such thing has its own `REFUSED` line.

What is this project's:

- **The committer that GitHub writes** (the name `GitHub` with GitHub's own no-reply address; the exact pair is
  `MERGE_COMMITTER` in `tools/leakcheck.py`) is not matched on a commit with two or more parents: those are the merge
  commits GitHub's queue writes. As an author, with another name, or on a commit with one parent, it is matched like
  any other, and the rest of such a merge commit is read like any other. No file holds that address in one piece,
  because an address rule would find it there.
- **The guard's own file.** `tools/disclosure_guard.py` holds the control lines of its structural rules, so a version
  of it is red unless the exceptions file (`publication-exceptions.tsv` in the private dir: exact path, blob id,
  reason) names that exact version. A change that touches it always prints that a person must read it. No other file
  is exempt (`tools/pre-commit` no longer is), and none by its name alone.
- **PUBLISH-EXCLUDE** of the base, of the commit or of its parent: an added or changed path under an entry is a finding
  (`publish-exclude-path`), with the path masked.
- **The private folder.** Terms and exceptions never come from the tree that is judged. By hand, without `--private-dir`, the
  folder is `<repo>/private/` (gitignored); the run is refused when the revision under judgement, or the one that is checked
  out, tracks a path there.

Known limits:

- A whole new file is read, so a term that the base already held in a file is a finding as soon as a change touches
  that file. Today's tree is clean; a rule added to the vocabulary later can make an untouched line red in this way.
- Reading a merge against each parent reads again what the other parent already held. For a merge of main into a
  branch, and for the queue's own merge commit, that is every file main changed since the branch left it. Those files
  are public already, but if one matches the vocabulary as it is today the scan is red. Rebase the branch onto main.
- The names and addresses of authors and committers are scanned with the same rules as text. A rule that matches a
  contributor's own name or address makes every commit by that person red: such a rule does not belong in the
  vocabulary of a repository that publishes its commits.
- Neutrality terms are never loaded in `commits`.
- The pull request's own commits are public from the moment its branch is pushed to the public repository
  (`refs/pull/N/head`). This gate protects main's history; it is not the first disclosure. Scan before you push.
- The PR's title and body edited after the merge, comments, reviews, and tags or notes pushed by themselves are not
  part of a merge and cannot be held by this gate.
- gitleaks (gates 4 and 5) already reads every commit of the range, each merge against each parent (`--log-opts "-m
  BASE..HEAD"`); the negative control plants a key that the next commit removes (`gitleaks-red-history`).
- To read the whole history once (after a change of the scan or of the vocabulary), by hand:
  `python3 -I tools/leakcheck.py commits --all-history --private-dir PRIVATE_DIR`, with a larger
  `COMPOSEIO_LEAKCHECK_SCAN_SECONDS`. The queue never passes `--all-history` or `--max-commits`.

## Cleanup, for ComposeIO

A pushed change:

- adds or changes no path that `PUBLISH-EXCLUDE` names;
- adds no generated or scratch file:
  - anything under `.qa/`, `__pycache__/`, `.venv/` or any `private/` folder;
  - any file whose name contains `.bak`;
  - any re-rendered `python/tests/render/captures/*.png`;
- keeps its diffstat inside the scope its brief declares. Every changed path, deletions included, must match a
  `--scope` glob.

`tools/cleanup_check.py` checks all three and exits 1 on a violation. The negative-control cases `red-cleanup` and
`green-cleanup` in `tests/leakcheck/fixtures/cases.tsv` prove that it fires.

## Neutrality rules do not apply here

The disclosure guard can also load generic neutrality rules: agent ids and corpus ids, read from
`FACTLATTICE_NEUTRALITY_TERMS`. **They are not used for ComposeIO**, because HoP's selection allows agent role names
in text. The selection is recorded as the project owner's decision (a private record). Quoted verbatim, except for one
company name, which the vocabulary blocks and which is shown here as `[the ZB company]`:

> "Block secrets, private host names and IP addresses, absolute home, Dropbox and drive paths, [the ZB company] names,
> BSG game files and the vendor R503 PDF manuals; allow your name, your project names (BSG, carousel, R503, Haven,
> Gnomon) and agent role names such as Plumb and composeux-architect in text"

The rest of what a neutrality list would cover is blocked by the private vocabulary's `org-zb` rules:

- that company's name;
- its corpus ids, by one prefix rule over the registered id prefixes;
- its product and component names.

These rules are built from named sources, not from a sweep: the corpus registry that the engine loads, and that
company's portfolio overview. The vocabulary file's header names both. A term whose owner or origin is unclear is
left out until it is decided, never added by guess.

The scans therefore run **without** `--require-neutrality-terms`. Every guard run prints this line, and it is
expected:

    ⚠️  neutrality terms: NOT LOADED, no input named (set FACTLATTICE_NEUTRALITY_TERMS or pass --neutrality-terms); the neutrality-agent-id and neutrality-corpus-id rules were NOT checked.

It reports this decision. It is not a failure.

### Asking for them anyway

A run can ask for the neutrality rules, for example before a decision to change the selection above:

    python3 -I tools/leakcheck.py diff --base BASE --head HEAD --private-dir PRIVATE_DIR --neutrality-terms TERMS.json [--neutrality-contexts CTX.json]

`leakcheck.py` never reads `FACTLATTICE_NEUTRALITY_TERMS` (or the contexts or registry variables) from the environment: it removes
them before the guard runs, so a setting left in a shell cannot switch the rules on. The flag runs the guard with
`--require-neutrality-terms`, so a missing, stale (over 6 hours) or unusable file refuses; it never passes. The terms file is
generated at run time by the tool that owns its sources, on the machine that holds them (it goes stale after 6 hours, so it is
never committed and never copied to the self-hosted runner). Two things are different in this mode:

- the guard runs over the numbered objects that the scan wrote, so an agent id that equals the stem of an `agents/<stem>.md`
  file is not exempt in `diff` and `tree`;
- a corpus id is exempt when `corpora/<id>/` holds a `.lts` file at the merge base (the revision, in `tree` mode). The guard reads
  that through its engine's registry loader, so the FactLattice engine must be importable by the interpreter that runs it;
  when it is not, the guard prints "registry unreadable" and exempts nothing (the public directories then show as findings);
- a short id (an agent id or a corpus id of three characters or fewer) found in the bytes of a binary file is a NEEDS-EYES
  warning, not red and not dropped, because compressed data holds every two-letter token by chance: it is listed by file, byte
  offset and rule name (never the id) in the output and the JSON report, and the RESULT lines state the count. The exit code is
  not changed by it, so a person has to read it. A short id is red in text files and in a PNG's decoded text chunks. Every longer
  id is matched in binary files as before. For these generated ids only (the guard's own reading): compressed PDF streams, gzip and
  UTF-16 are not decoded. The private terms are read by the scan in every reading that `docs/leakcheck/SCAN.md` lists. In the default run no PNG is parsed; when asked, the bytes a PNG's compressed text chunks may inflate to are capped,
  and a cap that is hit is a NEEDS-EYES line naming the file.

Run this way against the already-public range, an agent role name in a commit message is still a finding. That is the owner's
decision above showing itself, not a defect of the rule: the rules are for a deliberate look, not for the queue.

(Spec: `CXC-SCL-NEUTRALITY-OFF-UNLESS-ASKED` and `CXC-SCL-NEUTRALITY-OPT-IN-STAYS-HONEST`, corpora/platform-specs/96.)
