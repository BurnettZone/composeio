# The pre-push leak check

A landing refuses a change that holds a whole email address, a private IP address, an absolute home path or a credential-shaped string,
and it refuses a commit whose message, author or committer, or file name does. None of those rules needs the private vocabulary: they are
shapes. This check runs the gate's own tool on your machine over the commits you are about to push, so you find them before the landing does.

## What runs

`.githooks/pre-push` does two things with git's ref lines (it reads them once and gives the same text to both):

1. `python3 tools/leakcheck.py commits --structural-only --head <sha> --base <boundary>` for each pushed ref: the merge gate's own reader
   and rules (see SCAN.md), over every commit the push adds (commits on no remote-tracking ref). It reads each commit's message, author and
   committer (`identity-not-noreply`), every added or changed file whole (names, binaries, renames, type changes, symlinks, merges), and
   `PUBLISH-EXCLUDE`. It never prints matched text, a file name that holds a finding, or any part of a rule.
2. Gnomon's live `tools/pre_push_leak_check.py`, with the same arguments and the same ref lines, when it is found (below).

The push fails when either refuses. Exit codes of `leakcheck.py`: 0 green, 1 red or refused, 2 could not run.

### What it does NOT run (it says so on every run)

`--structural-only` reads no private file. The **private-term rules did NOT run** (vocabulary, denylist, exceptions): names of clients,
products, corpora, hosts and agents are not checked, so a green here is never "no private term present". gitleaks does not run either. The
landing still runs all of them. A change to `tools/disclosure_guard.py` reads red in this mode (its exceptions row is private): hand it on.

### One rule source

The structural rules are in `tools/leakcheck_structural_rules.tsv` (email, private IPv4 ranges, Windows home path, credential shapes) and
`tools/disclosure_guard.py` (`BUILTIN_RULES`: Linux and macOS home paths). `leakcheck.py` loads both in **every** mode, the gate included,
so the local check and the landing cannot drift. Controls in that file are written with `{u+XX}` tokens so the file holds no whole address.
It is a lexical tripwire: an address split over lines, encoded, or spelled out is not found. Exempt by design: GitHub's noreply form and
the git user of a forge host, reserved example domains and `.local`, image names with a pixel-density suffix, and version numbers. No line is exempt by its shape.

A file a person has read and cleared is named in `tools/leakcheck_structural_exceptions.tsv`: exact path, blob id and reason, the format
and the key of the gate's private exceptions file. Every mode loads it, for the structural rules only; identities, messages, file names and
private terms still read the file. Today it holds one row: the npm lockfile of `services/node-red-composeio`, whose deprecation notice
names a third party's maintainer ("third-party npm deprecation notice; not our address"). **Because the row is keyed by the blob, the next
change of that file reads red again.** That is intended: read the new version, and if it is clean of our own addresses, write its new blob id
(`git rev-parse HEAD:<path>` after the commit, or `git hash-object <path>`) into the row. A change to the exceptions file is a change to what
the gate lets through: a person reads it.

One exact line of one exact file can be cleared with `tools/leakcheck_structural_line_exceptions.tsv`: exact path, the SHA-256 of the line's text (without the line end) and a reason. In the default run no rule reads that line (the structural rules and the private vocabulary skip it). A run with `--neutrality-terms` (off unless asked for) hands the whole file, that line included, to `disclosure_guard.py`, which reads it with the neutrality rules. Every other line of the file, the same line in another file and a changed line are read as before. Today it holds one row: the copyright line of the xboot/xstar licence in `cyd/NOTICE`, which has to be copied word for word. Only the hash is written down.

### Pushes that add no commit

A branch delete, and a tag or new branch that points at commits already on a remote-tracking ref **of the remote this push goes to** (the hook's
first argument: a remote name, or the address when you push by address), pass with a line that says why
(`nothing to check`). A range that holds no commit is never a pass for `leakcheck.py` itself (it refuses). If the remote's commit is not in
your clone (a force push over something you have not fetched), the hook refuses and says to fetch first.

A commit that only another remote holds (an internal mirror, say) is NOT published by this push's standard: it is read. When you push to an
address that none of your remotes names, no remote-tracking ref is trusted, so every commit not on the remote's own tip is read (and more
than 200 are refused: split the change).

### Annotated tags

An annotated tag object is read whatever commit it points at (`leakcheck.py tag --object <id>`: the tagger line and the message, with the
public structural rules, the tagger's address held to the same noreply rule as an author's; a tag of a tag is read through both objects).
A lightweight tag is only a ref, so it has nothing of its own to read.

### What a builder sees when `tools/disclosure_guard.py` changes

Any edit of `tools/disclosure_guard.py`, a comment included, is red on push. That is by design: the file holds the control lines of the
guard's own home-path rules, so any version of it that the gate has not read matches those rules, and its one exception is private and keyed
by that exact version. The hook prints the file's place (`path #N tools/disclosure_guard.py`) with the rule names `absolute-home-path` and
`absolute-linux-home`. **A builder cannot clear it locally and must not try** (no `--no-verify`, no edit of the rules or the exceptions file to
get past it). Exceptions to this gate are HoP's decision, made through git-expert: report the change as "needs the gate's exception" and
hand it on. The same holds for any other red the hook gives that you cannot trace to your own change.

Rules and exceptions are read by the hook from the worktree being pushed, and by the merge gate from main: a branch that edits
`tools/leakcheck_structural_exceptions.tsv` is green here and red at the gate until a person has merged it.

## Set up

This repository already wires its hooks with `git config core.hooksPath .githooks` (once per clone, local only; it also activates
`.githooks/pre-commit`). There is no separate setup step. **Confirm the hook is armed**: git skips a missing or non-executable hook without a
word (a branch cut before this existed has none):

    git config core.hooksPath          # prints .githooks
    test -x .githooks/pre-push && echo armed

Write test values in parts (`"jdoe" + "@" + "mail" + ".net"`) so no file holds a whole address. Never push with `--no-verify`.

## Gnomon's pre-push leak check (chained)

Gnomon's installer writes its hook into `<git common dir>/hooks/pre-push`, which git never reads when `core.hooksPath` is set, so
`.githooks/pre-push` runs Gnomon's **live** script itself, never a copy in a clone. It does not guess where that script is: it asks Gnomon's
own resolver, `python3 -I <root>/tools/install_pre_push.py --where`, where `<root>` is `GNOMON_PROJECT_ROOT`, else `$HOME/gnomon`. Exit 0
prints the live script's path, and the hook runs that script with git's arguments and the same ref lines. Exit 2 (no live check
installed), a missing installer, any other failure or a path that is not a file: one line says Gnomon's check **did NOT run** and why (never
the path), and the push goes on with the ComposeIO check alone (not a failure). If your Gnomon is elsewhere, export `GNOMON_PROJECT_ROOT`.

Gnomon's own `install_pre_push.py --verify <clone>` now passes this repository (it looks under `core.hooksPath`). A `PATH` command that
names the resolver is a future follow-up.
