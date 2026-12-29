"""The merge queue's self-hosted macOS runner is reachable from one job of one workflow, only for a merge group, and only by choice.

The required `macos` job of .github/workflows/merge-queue.yml runs on GitHub's macos-15 unless the repository variable
QUEUE_MACOS_RUNNER is `self-hosted`; then its merge-group run goes to a self-hosted machine. A workflow that could run on that
machine from a pull request would run a change's own code there before anyone reviewed it, so this test holds:

  1. no workflow file but merge-queue.yml names the label `composeio-queue-mac`, or has a job whose runner labels are a
     self-hosted set that this machine would also satisfy (a runner takes a job when it has every label the job asks for); a
     runner that is not a plain label or list of labels cannot be read, so in another file it is refused too;
  2. in merge-queue.yml every job's `runs-on` and `if` are EVALUATED for every event and a range of values of the variable: the
     machine is reached only by a job that names the label, only for a merge group with the variable at `self-hosted`
     (GitHub compares strings without regard to case), and unset, empty and any other value select a hosted runner;
  3. exactly one job, in any file, names the label; the workflow starts only on pull_request and merge_group;
  4. the job's Homebrew step never installs on the self-hosted runner (its user may not write to Homebrew's folders): there it
     only checks that python3.13 and mosquitto are on the PATH and stops, naming the missing one; on GitHub's image it installs;
  5. merge-gate's verdict covers both modes: with the variable at `self-hosted` a pull request wants `macos` skipped, otherwise
     it wants `success`, and a merge group wants `success` in both.

`violations(files)` judges {file name: text}; the real tree must have none, and each planted fault must be caught.
"""
import ast
import json
import pathlib
import re
import shutil
import subprocess

import pytest

import yaml  # a dependency of the package: a missing module fails this test, it is never skipped

WORKFLOWS = pathlib.Path(__file__).resolve().parents[2] / ".github" / "workflows"
QUEUE = "merge-queue.yml"
LABEL = "composeio-queue-mac"
VARIABLE = "QUEUE_MACOS_RUNNER"
RUNNER = {"self-hosted", "macos", "arm64", LABEL}  # the labels the machine has, lower case (GitHub matches labels without case)
TRIGGERS = {"pull_request", "merge_group"}
EVENTS = ["pull_request", "merge_group", "pull_request_target", "push", "workflow_dispatch", ""]
VALUES = [None, "", "hosted", "self-hosted", "Self-Hosted", "SELF-HOSTED", " self-hosted", "self-hosted ", "self hosted", "true", "other"]


def is_self_hosted(value):
    """GitHub's `==` on two strings ignores case; nothing else makes a value equal to `self-hosted`."""
    return (value or "").lower() == "self-hosted"


# ---- a small evaluator for the part of GitHub's expression language that a runner choice uses -----------------------------

def evaluate(expr, event, value):
    """-> the value of `${{ expr }}` for one event and one value of the variable (None = unset), or raises ValueError."""
    text = expr.strip()
    m = re.fullmatch(r"\$\{\{(.*)\}\}", text, re.S)
    if not m:
        return expr
    src = m.group(1).replace("&&", " and ").replace("||", " or ").strip()
    return walk(ast.parse(src, mode="eval").body, event, value)


def walk(n, event, value):
    handler = NODES.get(type(n))
    if handler is None:
        raise ValueError(f"cannot evaluate {ast.unparse(n)!r}")
    return handler(n, event, value)


def _constant(n, event, value):
    return n.value


def _name(n, event, value):
    if n.id not in ("true", "false", "null"):
        raise ValueError(f"cannot evaluate {n.id!r}")
    return {"true": True, "false": False, "null": None}[n.id]


def _boolop(n, event, value):
    is_and, got = isinstance(n.op, ast.And), None
    for v in n.values:
        got = walk(v, event, value)
        if truthy(got) != is_and:  # `a && b` stops at a falsy value, `a || b` at a truthy one
            return got
    return got


def _compare(n, event, value):
    if len(n.ops) != 1 or not isinstance(n.ops[0], (ast.Eq, ast.NotEq)):
        raise ValueError(f"cannot evaluate {ast.unparse(n)!r}")
    a, b = walk(n.left, event, value), walk(n.comparators[0], event, value)
    same = a.lower() == b.lower() if isinstance(a, str) and isinstance(b, str) else a == b
    return same if isinstance(n.ops[0], ast.Eq) else not same


def _attribute(n, event, value):
    known = {"github.event_name": event, "github.run_id": "1", f"vars.{VARIABLE}": "" if value is None else value}
    if ast.unparse(n) not in known:
        raise ValueError(f"cannot evaluate {ast.unparse(n)!r}")
    return known[ast.unparse(n)]


def _call(n, event, value):
    name = n.func.id if isinstance(n.func, ast.Name) else None
    args = [walk(a, event, value) for a in n.args]
    if name == "fromJSON" and len(args) == 1:
        return json.loads(args[0])
    if name == "format" and args:
        return str(args[0]).format(*args[1:])
    raise ValueError(f"cannot evaluate {ast.unparse(n)!r}")


NODES = {ast.Constant: _constant, ast.Name: _name, ast.BoolOp: _boolop, ast.Compare: _compare, ast.Attribute: _attribute, ast.Call: _call}


def truthy(v):
    return bool(v) if not isinstance(v, (list, dict)) else True


# ---- reading a job ------------------------------------------------------------------------------------------------------

def labels_of(runs_on):
    """-> a set of lower-case labels from an evaluated `runs-on`, or None when it is not a label or a list of labels."""
    if isinstance(runs_on, str):
        return {runs_on.lower()}
    if isinstance(runs_on, list) and all(isinstance(x, str) for x in runs_on):
        return {x.lower() for x in runs_on}
    return None


def reaches(labels):
    return labels is not None and "self-hosted" in labels and labels <= RUNNER


def names_label(job):
    return LABEL in json.dumps(job.get("runs-on")).lower()


def runs(job, event, value):
    cond = job.get("if")
    if cond is None:
        return True
    expr = str(cond).strip()
    return truthy(evaluate(expr if expr.startswith("${{") else "${{ " + expr + " }}", event, value))


def triggers(wf):
    on = wf.get("on", wf.get(True))  # YAML 1.1 reads the key `on` as true
    return {on} if isinstance(on, str) else set(on or [])


def case_faults(name, key, job, event, value):
    """-> the faults of one job for one event and one value of the variable (a job that does not run has none)."""
    runs_on = job.get("runs-on")
    try:
        if not runs(job, event, value):
            return []
    except (ValueError, SyntaxError):
        if names_label(job):
            return [f"{name}: job {key}: its `if` cannot be evaluated here"]
    try:
        got = evaluate(runs_on, event, value) if isinstance(runs_on, str) else runs_on
    except (ValueError, SyntaxError) as e:
        return [f"{name}: job {key}: its `runs-on` cannot be evaluated here ({e})"]
    labels = labels_of(got)
    if labels is None:
        return [f"{name}: job {key} runs on {got!r} on {event or 'no event'} with {VARIABLE}={value!r}, not on labels"]
    want = event == "merge_group" and is_self_hosted(value) and names_label(job)
    out = []
    if reaches(labels) and not want:
        out.append(f"{name}: job {key} reaches the self-hosted runner on {event or 'no event'} with {VARIABLE}={value!r}: {sorted(labels)}")
    if want and LABEL not in labels:
        out.append(f"{name}: job {key} does not select the runner on merge_group with {VARIABLE}={value!r}: {sorted(labels)}")
    if names_label(job) and not is_self_hosted(value) and "self-hosted" in labels:
        out.append(f"{name}: job {key}: {VARIABLE}={value!r} (not `self-hosted`) selects a self-hosted runner on {event or 'no event'}")
    return out


def queue_job_faults(name, key, job):
    """Judge one job of merge-queue.yml: a plain runner by its labels, an expression for every event and value of the variable."""
    runs_on = job.get("runs-on")
    if isinstance(runs_on, list) or (isinstance(runs_on, str) and "${{" not in runs_on):
        return [f"{name}: job {key} reaches the self-hosted runner on every event: {runs_on}"] if reaches(labels_of(runs_on)) else []
    return [f for event in EVENTS for value in VALUES for f in case_faults(name, key, job, event, value)]


def other_file_faults(name, key, job):
    runs_on = job.get("runs-on")
    labels = labels_of(runs_on)
    if isinstance(runs_on, str) and "${{" in runs_on or labels is None:
        return [f"{name}: job {key} has a runner that is not written out: {runs_on!r}"]
    if reaches(labels):
        return [f"{name}: job {key} runs on a set of labels that the queue's runner satisfies: {runs_on}"]
    return []


def file_faults(name, text):
    """-> (faults, [(file, job) naming the label]) of one workflow file."""
    wf = yaml.safe_load(text)
    out = [f"{name} names the label {LABEL}"] if name != QUEUE and re.search(re.escape(LABEL), text, re.I) else []
    naming = []
    for key, job in (wf.get("jobs") or {}).items():
        naming += [(name, key)] if names_label(job) else []
        out += queue_job_faults(name, key, job) if name == QUEUE else other_file_faults(name, key, job)
    extra = triggers(wf) - TRIGGERS
    return out + ([f"{name}: triggers {sorted(extra)} besides pull_request and merge_group"] if name == QUEUE and extra else []), naming


def violations(files):
    out, naming = [], []
    for name, text in sorted(files.items()):
        faults, named = file_faults(name, text)
        out, naming = out + faults, naming + named
    if len(naming) != 1:
        out.append(f"{len(naming)} jobs name the label {LABEL}, not exactly one: {naming}")
    return out + [f"{name}: job {key} names the label; only {QUEUE} may" for name, key in naming if name != QUEUE]


def real_files():
    files = {f.name: f.read_text(encoding="utf-8") for f in sorted(WORKFLOWS.iterdir()) if f.suffix in (".yml", ".yaml")}
    assert QUEUE in files, f"{QUEUE} is not in {WORKFLOWS}: nothing was checked"
    return files


def queue_job():
    return yaml.safe_load(real_files()[QUEUE])["jobs"]["macos"]


def test_the_queue_runner_is_guarded():
    assert violations(real_files()) == []


def test_the_real_tree_has_the_job_this_test_guards():
    """A check that can only pass is a finding: it must have observed the job and the runner it picks."""
    wf = yaml.safe_load(real_files()[QUEUE])
    assert [k for k, j in wf["jobs"].items() if names_label(j)] == ["macos"]
    job = wf["jobs"]["macos"]
    picks = {(e, v): labels_of(evaluate(job["runs-on"], e, v)) for e in EVENTS for v in VALUES if runs(job, e, v)}
    assert {k for k, got in picks.items() if got and LABEL in got} == {("merge_group", v) for v in VALUES if is_self_hosted(v)}
    assert labels_of(evaluate(job["runs-on"], "merge_group", None)) == {"macos-15"}, "unset must select the hosted runner"
    assert not runs(job, "pull_request", "self-hosted") and runs(job, "pull_request", None) and runs(job, "merge_group", "self-hosted")


# ---- the planted faults -------------------------------------------------------------------------------------------------

def plant(text, old, new):
    assert text.count(old) == 1, "the fault was not planted: its text is not there exactly once"
    return text.replace(old, new)


SECOND = "name: z\non: pull_request\njobs:\n  x:\n    runs-on: {}\n    steps:\n      - run: 'true'\n"
PLANTS = [  # (name, a second workflow, what a violation says, or None when it is not a violation)
    ("a second workflow names the label", SECOND.format(f"[self-hosted, macOS, ARM64, {LABEL}]"), "names the label"),
    ("a second workflow names the label in a comment", "# " + LABEL + "\n" + SECOND.format("ubuntu-latest"), "names the label"),
    ("a second workflow asks for self-hosted alone", SECOND.format("self-hosted"), "satisfies"),
    ("a second workflow asks for self-hosted macOS", SECOND.format("[self-hosted, macOS]"), "satisfies"),
    ("a second workflow asks for self-hosted ARM64 in other case", SECOND.format("[Self-Hosted, arm64]"), "satisfies"),
    ("a second workflow's runner is an expression", SECOND.format("${{ matrix.runner }}"), "not written out"),
    ("a second workflow's runner is a group", SECOND.format("{group: default}"), "not written out"),
    ("a second workflow asks for another self-hosted label", SECOND.format("[self-hosted, macOS, composeio-private-vocab]"), None),
]


@pytest.mark.parametrize("name,text,say", PLANTS, ids=[p[0] for p in PLANTS])
def test_NEG_another_workflow_that_reaches_the_runner_is_caught(name, text, say):
    files = real_files()
    assert violations(files) == []
    found = violations({**files, "z.yml": text})
    if say is None:  # a label set the machine does not satisfy: not a violation
        assert found == []
    else:
        assert any(say in v for v in found), found


MERGE_GROUP = "github.event_name == 'merge_group'"
IF = f"    if: {MERGE_GROUP} || vars.{VARIABLE} != 'self-hosted'\n"
SELECT = f"{MERGE_GROUP} && vars.{VARIABLE} == 'self-hosted' && fromJSON"
# The job is guarded twice (its `if` skips a pull request when the variable says self-hosted, and `runs-on` picks the self-hosted
# labels only for a merge group), so a fault that opens a pull request to the machine has to undo both.
QUEUE_PLANTS = [  # (name, [(text to replace in merge-queue.yml, replacement)], what a violation says)
    ("the merge_group guard removed", [(IF, ""), (SELECT, f"vars.{VARIABLE} == 'self-hosted' && fromJSON")], "reaches the self-hosted runner on pull_request"),
    ("a pull_request trigger on the job", [(IF, f"    if: {MERGE_GROUP} || github.event_name == 'pull_request' || vars.{VARIABLE} != 'self-hosted'\n"),
                                           (SELECT, f"({MERGE_GROUP} || github.event_name == 'pull_request') && vars.{VARIABLE} == 'self-hosted' && fromJSON")],
     "reaches the self-hosted runner on pull_request"),
    ("the guard removed from `runs-on` only is caught by nothing, the `if` still skips the pull request",
     [(SELECT, f"vars.{VARIABLE} == 'self-hosted' && fromJSON")], None),
    ("the default is self-hosted", [(f"vars.{VARIABLE} == 'self-hosted' && fromJSON", f"vars.{VARIABLE} != 'hosted' && fromJSON")], "(not `self-hosted`) selects a self-hosted runner"),
    ("the default is self-hosted in `if` and `runs-on`", [(IF, f"    if: {MERGE_GROUP} || vars.{VARIABLE} == 'self-hosted'\n"),
                                                          (f"vars.{VARIABLE} == 'self-hosted' && fromJSON", f"vars.{VARIABLE} != 'hosted' && fromJSON")],
     "(not `self-hosted`) selects a self-hosted runner"),
    ("unset selects self-hosted", [(f"{MERGE_GROUP} && vars.{VARIABLE} == 'self-hosted' && fromJSON", f"{MERGE_GROUP} && fromJSON")], "(not `self-hosted`) selects a self-hosted runner"),
    ("the variable is not read", [(f"vars.{VARIABLE} == 'self-hosted' && fromJSON", "true && fromJSON")], "(not `self-hosted`) selects a self-hosted runner"),
    ("no hosted fallback", [("|| 'macos-15' }}", "}}")], "not on labels"),
    ("a second job names the label", [("  plugins:\n", f"  other:\n    runs-on: [self-hosted, macOS, ARM64, {LABEL}]\n    steps:\n      - run: 'true'\n\n  plugins:\n")], "2 jobs name the label"),
    ("a second job reaches the machine", [("  plugins:\n", "  other:\n    runs-on: [self-hosted, macOS]\n    steps:\n      - run: 'true'\n\n  plugins:\n")], "reaches the self-hosted runner"),
    ("another trigger", [("on:\n  pull_request:\n", "on:\n  pull_request_target:\n  pull_request:\n")], "pull_request_target"),
]


@pytest.mark.parametrize("name,edits,say", QUEUE_PLANTS, ids=[p[0] for p in QUEUE_PLANTS])
def test_NEG_a_fault_in_the_queue_workflow_is_caught(name, edits, say):
    files = real_files()
    assert violations(files) == []
    text = files[QUEUE]
    for old, new in edits:
        text = plant(text, old, new)
    found = violations({**files, QUEUE: text})
    if say is None:  # one guard of two is enough: the machine is still unreachable
        assert found == []
    else:
        assert any(say in v for v in found), found


def test_NEG_the_label_gone_is_caught():
    files = real_files()
    found = violations({**files, QUEUE: files[QUEUE].replace(LABEL, "composeio-other")})
    assert any("0 jobs name the label" in v for v in found), found


# ---- merge-gate's verdict, in both modes ---------------------------------------------------------------------------------

BASH = shutil.which("bash")
OTHERS = {"SUITE": "success", "COMPOSEBUS": "success", "RENDER": "success", "PYTHON": "success", "PLUGINS": "success", "LIMITS": "success"}


def verdict(event, mode, macos, leak=None, text="true"):
    wf = yaml.safe_load(real_files()[QUEUE])
    decide = next(s for s in wf["jobs"]["merge-gate"]["steps"] if s.get("id") == "decide")
    assert decide["env"]["MACOS_RUNNER"] == f"${{{{ vars.{VARIABLE} }}}}", "the gate does not read the variable"
    env = {**OTHERS, "PATH": "/usr/bin:/bin", "EVENT": event, "MACOS": macos, "MACOS_RUNNER": mode or "",
           "LEAK": leak or ("skipped" if event == "pull_request" else "success"), "TEXT_SAME": text}
    assert BASH, "bash is needed to run the gate's decision"
    return subprocess.run([BASH, "-e", "-c", decide["run"]], env=env, capture_output=True, text=True, timeout=60).returncode == 0


@pytest.mark.parametrize("mode", [None, "", "hosted", "other", "false"])
def test_the_gate_when_hosted(mode):
    assert verdict("pull_request", mode, "success")
    assert not verdict("pull_request", mode, "skipped")
    assert not verdict("pull_request", mode, "failure")
    assert verdict("merge_group", mode, "success")
    assert not verdict("merge_group", mode, "skipped")


@pytest.mark.parametrize("mode", ["self-hosted", "Self-Hosted"])
def test_the_gate_when_self_hosted(mode):
    assert verdict("pull_request", mode, "skipped")
    assert not verdict("pull_request", mode, "success")
    assert not verdict("pull_request", mode, "failure")
    assert verdict("merge_group", mode, "success")
    assert not verdict("merge_group", mode, "skipped")
    assert not verdict("merge_group", mode, "failure")


# ---- the Homebrew step: no install on the self-hosted runner ----------------------------------------------------------------

def brew_step(text):
    job = yaml.safe_load(text)["jobs"]["macos"]
    [step] = [x for x in job["steps"] if "brew install" in x.get("run", "")]
    others = [x["name"] for x in job["steps"] if x is not step and "brew " in x.get("run", "")]
    assert others == [], f"another step runs brew: {others}"
    return step


def run_brew_step(step, tmp_path, runner_environment, present):
    """-> (exit code, output, whether brew was called). `present` names the tools the PATH has; PATH holds nothing else."""
    stubs = tmp_path / f"stubs-{runner_environment}-{'-'.join(present) or 'none'}"
    stubs.mkdir()
    for tool in ("brew", *present):
        (stubs / tool).write_text('#!/bin/sh\necho "$0 $*" >> "$CALLS"\n')
        (stubs / tool).chmod(0o755)
    calls = tmp_path / f"calls-{stubs.name}"
    calls.write_text("")
    assert BASH, "bash is needed to run the step"
    r = subprocess.run([BASH, "-e", "-c", step["run"]], capture_output=True, text=True, timeout=60,
                       env={"PATH": f"{stubs}", "RUNNER_ENVIRONMENT": runner_environment, "CALLS": str(calls)})
    return r.returncode, r.stdout + r.stderr, "brew" in calls.read_text()


def test_the_self_hosted_runner_never_runs_brew_install(tmp_path):
    step = brew_step(real_files()[QUEUE])
    rc, out, brewed = run_brew_step(step, tmp_path, "self-hosted", ["python3.13", "mosquitto"])
    assert (rc, brewed) == (0, False), out
    for gone in (["mosquitto"], ["python3.13"], []):
        rc, out, brewed = run_brew_step(step, tmp_path, "self-hosted", gone)
        missing = {"python3.13", "mosquitto"} - set(gone)
        assert rc != 0 and not brewed and any(m in out for m in missing), (gone, rc, out)
    rc, out, brewed = run_brew_step(step, tmp_path, "github-hosted", [])
    assert (rc, brewed) == (0, True), out


BREW_PLANTS = [  # (name, text to replace, replacement)
    ("an unconditional brew install", "          if [ \"$RUNNER_ENVIRONMENT\" = self-hosted ]; then\n", "          brew install --quiet python@3.13 mosquitto\n          if [ \"$RUNNER_ENVIRONMENT\" = self-hosted ]; then\n"),
    ("a missing tool is not an error", "|| { echo \"macos: $tool is not on this self-hosted runner's PATH\"; exit 1; }", "|| true"),
    ("brew install on the self-hosted runner", "if [ \"$RUNNER_ENVIRONMENT\" = self-hosted ]", "if [ \"$RUNNER_ENVIRONMENT\" = never ]"),
]


@pytest.mark.parametrize("name,old,new", BREW_PLANTS, ids=[p[0] for p in BREW_PLANTS])
def test_NEG_a_brew_install_on_the_self_hosted_runner_is_caught(tmp_path, name, old, new):
    text = real_files()[QUEUE]
    step = brew_step(plant(text, old, new))
    caught = False
    rc, out, brewed = run_brew_step(step, tmp_path, "self-hosted", ["python3.13", "mosquitto"])
    caught |= brewed or rc != 0
    rc, out, brewed = run_brew_step(step, tmp_path, "self-hosted", ["python3.13"])
    caught |= rc == 0 or brewed
    assert caught, "the planted fault went unseen"
