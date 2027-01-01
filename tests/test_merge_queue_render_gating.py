"""merge-queue.yml: what may turn the one required check, `merge-gate`, green, and what may reach the self-hosted runner.

`violations(text)` judges a workflow TEXT: it reads the structure (triggers, conditions, needs, permissions, checkouts) and
it RUNS the shell steps that decide, taken from the YAML, under `bash -e` (what Actions uses when a step sets no `shell:`):
  - the gate's `decide` step, over the combinations of event, job results and text answer that are near an allowed one (GRID);
  - every step of the hosted test jobs, with stand-ins for python, pip, sudo and others that record their calls: each job must
    run exactly the commands listed here, and a step must be red when any one of them fails;
  - the leak check's `group` step (event, ref, PR number), over good and hostile refs;
  - its `base` step (the base must be the default branch's tip) and its `fetch` step (the group is exactly one merge of that
    PR), against real git repositories in the test's own folder that stand in for github.com.
Nothing else may change what a step does: jobs and steps may use only the keys, runners, permissions, shells, environments,
action versions and checkout settings listed here. ONE MORE TEST JOB needs one entry in HOSTED. A hosted step with an `id`
that stands in STEP_ENV has its own tests: `limits`/`check` in test_function_limits_gate.py. The other workflow files may
not answer for the gate or reach the self-hosted runner (`other_file_violations`). The real file must have no violation, and
every planted fault must be caught by the rule it breaks. What GitHub itself does (event payloads, the queue's refs and merge
commits, branch rules) is not proven here. GitHub runs this file in the job `suite`.
"""
import functools
import importlib.util
import itertools
import os
import pathlib
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unicodedata

import pytest

yaml = pytest.importorskip("yaml")

REPO = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "merge-queue.yml"
BASH = shutil.which("bash")
GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(not (BASH and GIT), reason="bash and git are needed to run the workflow's steps")

RUNNER = ["self-hosted", "macOS", "composeio-private-vocab"]
ON_GROUP = "github.event_name == 'merge_group'"
# The required `macos` job: GitHub's macos-15 unless the repository variable QUEUE_MACOS_RUNNER is `self-hosted`, and then, on a
# merge group only, a self-hosted runner (the labels python/tests/test_queue_mac_runner_is_guarded.py guards). On a pull request
# with the variable at `self-hosted` the job does not run.
MAC_ON = "github.event_name == 'merge_group' && vars.QUEUE_MACOS_RUNNER == 'self-hosted'"
MAC_RUNS_ON = "${{ " + MAC_ON + """ && fromJSON('["self-hosted", "macOS", "ARM64", "composeio-queue-mac"]') || 'macos-15' }}"""
MAC_IF = "github.event_name == 'merge_group' || vars.QUEUE_MACOS_RUNNER != 'self-hosted'"
MAC_CONCURRENCY = {"group": "${{ " + MAC_ON + " && 'composeio-queue-mac' || format('macos-{0}', github.run_id) }}", "cancel-in-progress": False}
ON_PR = "github.event_name == 'pull_request'"
EVENT_HEAD = "${{ github.event.merge_group.head_sha || github.event.pull_request.head.sha }}"
BASE = "${{ github.event.merge_group.base_sha }}"
HEAD = "${{ github.event.merge_group.head_sha }}"
DEFAULT = "${{ github.event.repository.default_branch }}"
REPOSITORY = "${{ github.repository }}"
NUMBER = "${{ steps.group.outputs.number }}"
STEP_ENV = {
    ("leakcheck", "group"): {"EVENT": "${{ github.event_name }}", "REF": "${{ github.ref }}", "DEFAULT": DEFAULT},
    ("leakcheck", "base"): {"BASE_SHA": BASE, "DEFAULT": DEFAULT, "REPO": REPOSITORY},
    ("leakcheck", "fetch"): {"NUMBER": NUMBER, "REF": "${{ github.ref }}", "BASE_SHA": BASE, "HEAD_SHA": HEAD, "REPO": REPOSITORY},
    ("leakcheck", "scan"): {"NUMBER": NUMBER, "HEAD_SHA": HEAD, "REPO": REPOSITORY,
                            "RUNNER_PRECONDITIONS": "${{ vars.RUNNER_PRECONDITIONS }}"},
    ("limits", "check"): {"EVENT": "${{ github.event_name }}", "DEFAULT": DEFAULT, "BASE_SHA": BASE, "HEAD_SHA": EVENT_HEAD},
    ("merge-gate", "text"): {"GH_TOKEN": "${{ secrets.GITHUB_TOKEN }}", "NUMBER": "${{ needs.leakcheck.outputs.number }}",
                             "REPO": REPOSITORY, "SCANNED": "${{ needs.leakcheck.outputs.pr_text_sha256 }}"},
}
SCAN = 'python3 -I tools/queue_leakcheck.py --head "$HEAD_SHA" --pr "$NUMBER" --repo "$REPO" --output "$GITHUB_OUTPUT"'


# What may change how a step runs, as the workflow has it today.
ADVISORY = "render-x86-advisory"
WORKFLOW_KEYS = {"name", "on", True, "permissions", "concurrency", "jobs"}
JOB_KEYS = {"name", "if", "needs", "runs-on", "timeout-minutes", "permissions", "env", "outputs", "steps"}
STEP_KEYS = {"id", "name", "if", "uses", "with", "env", "run", "shell", "working-directory"}
CONCURRENCY = {"group": "merge-queue-${{ github.event.pull_request.number || github.ref }}",
               "cancel-in-progress": "${{ github.event_name == 'pull_request' }}"}
CHECKOUT = "actions/checkout@11d5960a326750d5838078e36cf38b85af677262"
UPLOAD = "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02"
SETUP_PYTHON = "actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065"
PYTHONS = ("3.10", "3.11")  # the job `composebus-pythons`: the oldest Python composebus allows, and the first that refuses every dataclass default whose type has no hash
SHELLS = {None: ["-e"], "bash": ["--noprofile", "--norc", "-eo", "pipefail"]}  # a step's `shell:` -> bash's arguments on Actions


# ---- the test jobs: ONE list. The gate's fields, its allowed results and every rule below are made from it.

QUIET_PIP = {"COMPOSEIO_OVERLAY_ENV": "none", "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
NO_BYTECODE = {**QUIET_PIP, "PYTHONDONTWRITEBYTECODE": "1"}
HEADLESS = {**QUIET_PIP, "SDL_VIDEODRIVER": "dummy"}
APT = "sudo apt-get install -y --no-install-recommends"
SKIA = "144.0.post2"
RENDER_INSTALL = [
    "python3 -m venv RT/venv", "RT/venv/bin/pip install --quiet ./python/composebus",
    f"RT/venv/bin/pip install --quiet -e ./python[render,mqtt,terminal,ws,uart,mcp,dev] skia-python=={SKIA} pillow pysdl2-dll",
    "RT/venv/bin/pip install --quiet factlattice @ git+https://github.com/BurnettZone/factlattice@f568da63b365c273f0d36256c2459e96db253ff6",
    "RT/venv/bin/python -c import factlattice, factlattice_engine.tools, factlattice_engine.lint, composeio.decision_ops.core; print('factlattice import ok')",
    "RT/venv/bin/python -c import skia, platform; print('skia-python', skia.__version__, platform.system(), platform.machine())"]
GOLDEN = [f"# platform key: linux-aarch64-skia-python-{SKIA}", f"pattern_translucent_xform ok golden=platform/linux-aarch64-skia-python-{SKIA}"]


# The two checks of the job `macos`, as commands; test_the_macos_job_refuses_another_machine_or_version runs the first.
MACOS_IS = ("Darwin", "arm64", "3.13.", "15.1.0", SKIA, "1.6.1")
MACOS_CHECKS = [
    "RT/venv/bin/python -I -c import platform, unicodedata, skia, paho.mqtt; got = (platform.system(), platform.machine(), platform.python_version()[:5], "
    f"unicodedata.unidata_version, skia.__version__, paho.mqtt.__version__); print(*got); raise SystemExit(got != {MACOS_IS})",
    "RT/venv/bin/python -I -c import shutil; gone = [p for p in ('mosquitto', 'lsof', 'node') if not shutil.which(p)]; "
    "raise SystemExit(f'not found: {gone}' if gone else 0)"]


def suite(name, tests, job=None):
    return f"python: RT/venv/bin/python -m pytest -q -rfEs -p no:cacheprovider {tests} -o faulthandler_timeout=300 -o faulthandler_exit_on_timeout=true --junitxml=RT/{job or name}-out/{name}-junit.xml"


# a good log of a suite, and the logs that must turn a job red: nothing passed, whatever else it says
passed_log = ("12 passed, 3 skipped in 400.10s (0:06:40)",
              ["15 skipped in 3.00s", "3 xfailed in 1.00s", "SKIPPED [1] t.py:1: 5 passed in 1.00s\n15 skipped in 3.00s", ""])


def some_passed(name, job=None):
    return {f"{job or name}-out/{name}-suite.txt": passed_log}


# How `suite` and `limits` run tests of the checkout's own tests/ folder: no setting or module of the checkout changes what runs.
ALONE = "RT/venv/bin/python -I -B -m pytest -q -rfEs -p no:cacheprovider -c /dev/null --rootdir=. --noconftest --import-mode=importlib"

# "commands": every command the job gives to a stand-in, in order ("folder: command" when the folder is not the checkout's).
# "logs": a file that a step reads -> (a good text, the texts that must turn the job red).
HOSTED = {
    "suite": {"runs-on": "ubuntu-latest", "env": None, "logs": {}, "commands": [
        "python3 -I tests/leakcheck/negative_control.py --synthetic",
        "python3 -m venv RT/venv", "RT/venv/bin/pip install --quiet ./python/composebus[test]",
        "python/composebus: RT/venv/bin/python -m pytest -q -p no:cacheprovider tests",
        "RT/venv/bin/python -I -m pip install --quiet pyyaml", f"{ALONE} tests/test_listen_register.py tests/test_composeserver_backup.py tests/test_merge_queue_render_gating.py",
        f"{ALONE} tests/test_queue_leakcheck_reread.py"]},
    "composebus-pythons": {"runs-on": "ubuntu-24.04", "env": {"PIP_DISABLE_PIP_VERSION_CHECK": "1"},
                           "logs": {f"composebus-out/python-{v}.txt": passed_log for v in PYTHONS}, "commands": [
        cmd for v in PYTHONS for cmd in (
            f"python{v} -m venv RT/venv-{v}", f"RT/venv-{v}/bin/python -c import sys; assert sys.version_info[:2] == ({v.replace('.', ', ')}), sys.version",
            f"RT/venv-{v}/bin/pip install --quiet ./python/composebus[test]",
            f"python/composebus: RT/venv-{v}/bin/python -m pytest -q -rfEs -p no:cacheprovider tests")]},
    "render": {"runs-on": "ubuntu-24.04-arm", "env": HEADLESS,
               "logs": {"render-out/conformance-verify.txt": ("\n".join(GOLDEN), GOLDEN)},  # each line without the other is red
               "commands": [
        "sudo apt-get update", f"{APT} libegl1 libgl1 libexpat1 zlib1g", *RENDER_INSTALL, "RT/venv/bin/python -c import skia; print(skia.__version__)",
        "python: RT/venv/bin/python -m pytest -q -p no:cacheprovider tests/render --basetemp=RT/render-out/pytest --junitxml=RT/render-out/render-junit.xml",
        "python: RT/venv/bin/python -m composeio.render.conformance --verify --out-dir RT/render-out/conformance"]},
    "python": {"runs-on": "ubuntu-24.04-arm", "env": HEADLESS, "logs": some_passed("python"), "commands": [
        "sudo apt-get update", f"{APT} lsof libegl1 libgl1 libexpat1 zlib1g mosquitto", "sudo systemctl disable --now mosquitto",
        *RENDER_INSTALL, suite("python", "tests --ignore=tests/render"), "RT/venv/bin/pip install --quiet aiohttp>=3.9",
        "RT/venv/bin/python -m pytest -q -rfEs -p no:cacheprovider tests/test_listen_on_this_machine.py"]},
    "macos": {"runs-on": MAC_RUNS_ON, "env": {**NO_BYTECODE, **HEADLESS},
              "logs": {**some_passed("python", "macos"), **some_passed("plugins", "macos")}, "commands": [
        "brew install --quiet python@3.13 mosquitto", "python3.13 -m venv RT/venv", *RENDER_INSTALL[1:],
        "RT/venv/bin/pip install --quiet -r python/compose_plugins/tests/requirements.txt psutil", "RT/venv/bin/pip install --quiet paho-mqtt==1.6.1",
        *MACOS_CHECKS, suite("python", "tests", "macos"), suite("plugins", "compose_plugins/tests", "macos")]},
    "plugins": {"runs-on": "ubuntu-24.04", "env": NO_BYTECODE, "logs": some_passed("plugins"), "commands": [
        "sudo apt-get update", f"{APT} lsof", "node --version", "python3 -m venv RT/venv", "RT/venv/bin/pip install --quiet ./python/composebus",
        "RT/venv/bin/pip install --quiet -e ./python[dev] -r python/compose_plugins/tests/requirements.txt psutil",
        suite("plugins", "compose_plugins/tests")]},
    "limits": {"runs-on": "ubuntu-24.04", "env": {"PIP_DISABLE_PIP_VERSION_CHECK": "1"}, "logs": {}, "commands": [
        "python3 -I -m venv RT/venv", "RT/venv/bin/python -I -m pip install --quiet ruff==0.17.5 pytest pyyaml",
        f"{ALONE} tests/test_function_limits.py tests/test_function_limits_gate.py"]},
}
RUNS_ON = {**{k: j["runs-on"] for k, j in HOSTED.items()}, ADVISORY: "ubuntu-latest", "leakcheck": RUNNER, "merge-gate": "ubuntu-latest"}
JOB_ENV = {**{k: j["env"] for k, j in HOSTED.items()}, ADVISORY: HEADLESS}
# The job `macos` runs both suites one after the other on a 3-core Mac (13 to 17 minutes on a fast one), in one job.
MINUTES = {"macos": 90}
NO_HISTORY = {"merge-gate", "plugins", "composebus-pythons"}  # these check out one commit; the others take the whole history
GATE_VAR = {k: k.split("-")[0].upper() for k in HOSTED}  # the variable the gate's `decide` step reads for each test job
STEP_ENV["merge-gate", "decide"] = {"EVENT": "${{ github.event_name }}", **{GATE_VAR[k]: f"${{{{ needs.{k}.result }}}}" for k in HOSTED},
                                    "MACOS_RUNNER": "${{ vars.QUEUE_MACOS_RUNNER }}",
                                    "LEAK": "${{ needs.leakcheck.result }}", "TEXT_SAME": "${{ steps.text.outputs.same }}"}


def needs(job):
    n = job.get("needs", [])
    return [n] if isinstance(n, str) else list(n)


def step(job, step_id):
    return next((s for s in job.get("steps", []) if s.get("id") == step_id), {})


def clean_env(home, **extra):
    """An environment that cannot reach the operator's git settings, a hook's GIT_* variables, or the network."""
    return {"PATH": os.environ.get("PATH", ""), "HOME": str(home), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "file", **extra}


def bash_e(script, cwd, env):
    """-> (exit, {outputs}, log) of a step's `run:` text, run as Actions runs a step with no `shell:` key."""
    with tempfile.TemporaryDirectory(dir=cwd) as d:
        f, out = pathlib.Path(d, "step.sh"), pathlib.Path(d, "out")
        f.write_text(script, encoding="utf-8")
        out.write_text("", encoding="utf-8")
        r = subprocess.run([BASH, "-e", str(f)], cwd=cwd, env={**env, "GITHUB_OUTPUT": str(out)}, capture_output=True, text=True, timeout=60)
        return r.returncode, dict(ln.split("=", 1) for ln in out.read_text(encoding="utf-8").splitlines() if "=" in ln), r.stdout + r.stderr


# ---- the gate's decision ------------------------------------------------------------------------------------------------

EVENTS = ["pull_request", "merge_group", "pull_request_target", "push", "workflow_dispatch", ""]
RESULTS = ["success", "failure", "cancelled", "skipped", ""]
TEXTS = ["true", "false", "unreadable", "not-scanned", ""]
JOBS = len(HOSTED)
MODES = ["", "hosted", "self-hosted", "Self-Hosted", "other"]  # QUEUE_MACOS_RUNNER: only `self-hosted` (any case) is self-hosted
FIELDS = [EVENTS, *[RESULTS] * (JOBS + 1), TEXTS, MODES]  # event; the test jobs and leakcheck; text; the variable
MODE_AT = len(FIELDS) - 1
# `leakcheck` is skipped by design on a pull request. `macos` must succeed there too, unless the variable says `self-hosted`:
# then the job does not run on a pull request and the gate wants exactly `skipped`. On a merge group both modes want `success`.
def pr_results(mode):
    return tuple("skipped" if k == "macos" and mode.lower() == "self-hosted" else "success" for k in HOSTED)


ALLOWED = ({("pull_request", *pr_results(m), "skipped", t, m) for t in TEXTS for m in MODES}
           | {("merge_group", *["success"] * (JOBS + 1), "true", m) for m in MODES})


def others(start, at):
    """Every combination that has the values of ``start`` outside the two places ``at``."""
    return itertools.product(*(FIELDS[k] if k in at else [start[k]] for k in range(len(FIELDS))))


# Each combination runs in a subshell of its own, and the whole grid again for every planted fault that changes the step, so the
# grid is what the verdict can tell apart, not every pair of fields. `decide` reads `MACOS_RUNNER` in one place (the value `macos`
# must have on a pull request), `TEXT_SAME` on a merge group only, and `EVENT` in a `case` whose other arm reads nothing. So:
#   a. on both events, in BOTH modes, every one or two results that are not `success`, all the others `success`;
#   b. every one place changed, any value, from each of the three combinations next to the allowed ones (the allowed one of
#      a pull request, the same with `leakcheck` at `success`, and the allowed one of a merge group), in both modes;
#   c. two places changed, one of them the event, the text or a result, in `hosted` mode, and in `self-hosted` mode when one of the
#      two is `macos` or the event (the only places the mode makes a difference to): the event only to the other gate event (any
#      other event reaches the arm that reads nothing, which one place changed already shows), the text on a merge group only
#      (a pull request does not read it, which one place changed shows);
#   d. every value of the mode against every one other place, from each of those three in both modes (the allowed combinations
#      of a pull request with another spelling of `self-hosted` are among them).
MAIN = ("hosted", "self-hosted")
GATE_EVENTS = ("pull_request", "merge_group")
TEXT_AT, MACOS_AT = MODE_AT - 1, 1 + list(HOSTED).index("macos")
RESULT_AT = range(1, TEXT_AT)
STARTS = [a for m in MAIN for a in (("pull_request", *pr_results(m), "skipped", "true", m),
                                   ("pull_request", *["success"] * (JOBS + 1), "true", m),
                                   ("merge_group", *["success"] * (JOBS + 1), "true", m))]


def near(starts, at, event_only=False, text_on_group_only=False):
    for a in starts:
        for c in others(a, at):
            if (event_only and c[0] not in GATE_EVENTS) or (text_on_group_only and a[0] != "merge_group"):
                continue
            yield c


GRID = {c for a in STARTS for k in range(len(FIELDS)) for c in others(a, (k,))}  # b
for m in MAIN:
    for k in RESULT_AT:  # c
        if m == "hosted" or k == MACOS_AT:
            GRID.update(near([a for a in STARTS if a[MODE_AT] == m], (0, k), event_only=True))
        if m == "hosted":
            GRID.update(near([a for a in STARTS if a[MODE_AT] == m], (TEXT_AT, k), text_on_group_only=True))
    GRID.update(near([a for a in STARTS if a[MODE_AT] == m], (0, TEXT_AT), event_only=True, text_on_group_only=False))
GRID |= {c for a in STARTS for k in range(MODE_AT) for c in others(a, (k, MODE_AT))
         if k != 0 or c[0] in GATE_EVENTS}  # d
GRID |= {(e, *r, "true", m) for e in GATE_EVENTS for r in itertools.product(RESULTS, repeat=JOBS + 1)
         if 1 <= len(r) - r.count("success") <= 2 for m in MAIN}  # a
GRID = tuple(sorted(GRID))


SLICES = 20  # GRID is run in this many interleaved slices (every SLICES-th combination), so that each slice samples all of it


def run_decide(decide, combinations):
    """-> the codes of the `decide` step, one per combination, each in its own `set -e` subshell of one bash."""
    driver = (f"while IFS='|' read -r EVENT {' '.join(GATE_VAR.values())} LEAK TEXT_SAME MACOS_RUNNER; do\n"
              '  ( set -e; . "$STEP" ) >/dev/null 2>&1\n  echo $?\ndone\n')
    with tempfile.TemporaryDirectory() as d:
        f = pathlib.Path(d, "decide.sh")
        f.write_text(decide, encoding="utf-8")
        r = subprocess.run([BASH, "-c", driver], input="".join("|".join(c) + "\n" for c in combinations), cwd=d,
                           env=clean_env(d, STEP=str(f)), capture_output=True, text=True, timeout=300)
    codes = r.stdout.split()
    assert len(codes) == len(combinations), r.stderr
    return codes


@functools.lru_cache(maxsize=None)
def passing(decide):
    """-> the set of combinations of GRID for which the `decide` step exits 0. It stops after the first slice that holds a
    combination whose verdict is not ALLOWED's: that is a violation already, and the set it returns shows it (the combinations of
    the slices not run are taken as allowed's, so they add no difference). A step that does what ALLOWED says runs all of GRID."""
    got, judged = set(), set()
    for k in range(SLICES):
        part = GRID[k::SLICES]
        got |= {c for c, rc in zip(part, run_decide(decide, part)) if rc == "0"}
        judged.update(part)
        if any((c in got) != (c in ALLOWED) for c in part):
            return frozenset(got | (ALLOWED - judged))
    return frozenset(got)


# ---- the hosted test jobs -----------------------------------------------------------------------------------------------

# A stand-in records "folder|PYTEST_ADDOPTS|path arguments", and call number $FAIL exits $CODE. The path says which environment
# a command came from: a command of a virtual environment is recorded as RT/venv/bin/python, one of the runner's own as python3.
STUB = ('#!/bin/bash\necho "$PWD|$PYTEST_ADDOPTS|$0 $*" >> "$CALLS"\n'
        'if [ "$(wc -l < "$CALLS" | tr -d " ")" = "$FAIL" ]; then exit "$CODE"; fi\n')
STAND_INS = ["bin/python3", "bin/python3.10", "bin/python3.11", "bin/python3.13", "rt/venv-3.10/bin/python", "rt/venv-3.10/bin/pip",
             "rt/venv-3.11/bin/python", "rt/venv-3.11/bin/pip", "bin/brew", "bin/sudo", "bin/node", "bin/git", "bin/rm", "rt/venv/bin/python", "rt/venv/bin/pip"]
TESTS_FAILED, NONE_COLLECTED = 1, 5  # pytest's exit codes


@functools.lru_cache(maxsize=None)
def run_hosted(script, shell, folder, logs, fail=0, code=0):
    """-> (exit, (command, ...), what it wrote for later steps) of one hosted step; ``logs``: ((file, text), ...) it may read."""
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d).resolve()
        for x in STAND_INS:
            (root / x).parent.mkdir(parents=True, exist_ok=True)
            (root / x).write_text(STUB)
            (root / x).chmod(0o755)
        for x, text in logs:
            (root / "rt" / x).parent.mkdir(exist_ok=True)
            (root / "rt" / x).write_text(text + "\n")
        for x in ("step.sh", "calls", "later"):
            (root / x).write_text(script if x == "step.sh" else "")
        (root / "repo/python/composebus").mkdir(parents=True)
        env = clean_env(root, RUNNER_TEMP=str(root / "rt"), CALLS=str(root / "calls"), FAIL=str(fail), CODE=str(code),
                        GITHUB_ENV=str(root / "later"), GITHUB_PATH=str(root / "later"))
        env["PATH"] = f"{root / 'bin'}{os.pathsep}{env['PATH']}"
        r = subprocess.run([BASH, *SHELLS[shell], str(root / "step.sh")], cwd=root / "repo" / folder, env=env, capture_output=True, text=True, timeout=60)
        calls = []
        for ln in (root / "calls").read_text().splitlines():
            cwd, options, cmd = ln.replace(str(root / "rt"), "RT").split("|", 2)
            cmd = cmd.removeprefix(f"{root / 'bin'}/")
            where = os.path.relpath(cwd, root / "repo")
            calls.append(("" if where == "." else f"{where}: ") + (f"PYTEST_ADDOPTS={options} " if options else "") + cmd)
        return r.returncode, tuple(calls), (root / "later").read_text()


def own_step_faults(jobs):
    """The hosted steps that another test file runs: nothing may skip one, or run it in another shell or folder."""
    out = []
    for name, sid in STEP_ENV:
        changed = {"if", "shell", "working-directory"} & set(step(jobs[name], sid))
        if name in HOSTED and changed:
            out.append(f"job {name}, step {sid} sets {sorted(changed)}")
    return out


def hosted_job_faults(name, job):
    out, ran, logs, red = [], [], HOSTED[name]["logs"], set()
    good = {f: text for f, (text, _) in logs.items()}
    for s in job["steps"]:
        what = f"job {name}, step {s.get('name')!r}"
        if "run" not in s or (name, s.get("id")) in STEP_ENV:
            continue
        if s.get("if") not in (None, "${{ !cancelled() }}"):
            out.append(f"{what}: it runs only if {s['if']!r}")
        if "grep -qE" in s["run"] and s.get("if") is not None:
            out.append(f"{what}: it runs after a step failed, and says that no test passed")
        if "| tee" in s["run"] and not s["run"].rstrip().endswith('exit "${PIPESTATUS[0]}"'):
            out.append(f"{what}: a piped command's own exit code is not the step's")
        if s.get("shell") not in SHELLS:
            continue  # reported with the other keys
        args = (s["run"], s.get("shell"), s.get("working-directory", "."))
        rc, calls, later = run_hosted(*args, tuple(good.items()))
        ran += calls
        if rc != 0:
            out.append(f"{what}: exit {rc} when every command succeeds")
        if later:
            out.append(f"{what}: it changes the environment of later steps: {later.strip()}")
        out += [f"{what}: green although this failed (exit {code}): {cmd}" for i, cmd in enumerate(calls, 1) for code in (TESTS_FAILED, NONE_COLLECTED)
                if run_hosted(*args, tuple(good.items()), i, code)[0] == 0]
        red |= {(f, bad) for f, (_, bads) in logs.items() if f in s["run"] for bad in bads if run_hosted(*args, tuple({**good, f: bad}.items()))[0] != 0}
    out += [f"job {name}: green when {f} says {bad!r}" for f, (_, bads) in logs.items() for bad in bads if (f, bad) not in red]
    want = HOSTED[name]["commands"]
    if ran != want:
        new, gone = [c for c in ran if c not in want], [c for c in want if c not in ran]
        out.append(f"job {name} runs {new}, not {gone}" if new or gone else f"job {name} runs its commands in another order or number")
    return out


# ---- the leak check's refs ----------------------------------------------------------------------------------------------

SHA = "0123456789abcdef0123456789abcdef01234567"
QUEUE = "refs/heads/gh-readonly-queue/"
GOOD_REFS = [("main", f"{QUEUE}main/pr-7-{SHA}", "7"), ("main", f"{QUEUE}main/pr-123456-{SHA}", "123456"),
             ("release/1.x", f"{QUEUE}release/1.x/pr-42-{SHA}", "42")]
BAD_REFS = [  # (event, default branch, ref)
    ("pull_request", "main", f"{QUEUE}main/pr-7-{SHA}"), ("push", "main", f"{QUEUE}main/pr-7-{SHA}"),
    ("workflow_dispatch", "main", f"{QUEUE}main/pr-7-{SHA}"), ("", "main", f"{QUEUE}main/pr-7-{SHA}"),
    ("merge_group", "", f"{QUEUE}/pr-7-{SHA}"), ("merge_group", "main", ""), ("merge_group", "main", "refs/heads/main"),
    ("merge_group", "main", f"{QUEUE}other/pr-7-{SHA}"), ("merge_group", "m*n", f"{QUEUE}main/pr-7-{SHA}"),
    ("merge_group", "main", f"refs/heads/x/gh-readonly-queue/main/pr-7-{SHA}"),
    ("merge_group", "main", f"gh-readonly-queue/main/pr-7-{SHA}"), ("merge_group", "main", f"pr-7-{SHA}"),
    *(("merge_group", "main", f"{QUEUE}main/{tail}") for tail in [
        "", f"pr--{SHA}", f"pr-0-{SHA}", f"pr-07-{SHA}", f"pr-x-{SHA}", f"pr--7-{SHA}", f"pr-7 8-{SHA}", f"pr-7-8-{SHA}", "pr-7-", "pr-7",
        f"pr-7-{SHA}x", f"pr-7-{SHA[:-1]}", f"pr-7-{SHA.upper()}", f"x/pr-7-{SHA}", f"pr-9999999999-{SHA}", f"pr-7-{SHA}\nnumber=8",
        f"pr-7\nnumber=8-{SHA}", f"pr-7-{SHA}:refs/heads/main", f"pr-$(touch PWNED)-{SHA}", f"pr-`touch PWNED`-{SHA}",
        f"pr-7;touch PWNED;-{SHA}", f"pr-7-{SHA};touch PWNED", f'pr-7"; touch PWNED; "-{SHA}', f"pr-7'$(touch PWNED)'-{SHA}",
        f"pr-a[$(touch PWNED)]-{SHA}", f"pr-7-{SHA}&&touch PWNED", f"pr-../../8-{SHA}"])]


@functools.lru_cache(maxsize=None)
def group_step_faults(script):
    out = []
    with tempfile.TemporaryDirectory() as d:
        for default, ref, want in GOOD_REFS:
            rc, got, log = bash_e(script, d, clean_env(d, EVENT="merge_group", REF=ref, DEFAULT=default))
            if rc != 0 or got != {"number": want}:
                out.append(f"group step: good ref {ref!r} gave exit {rc}, {got} ({log.strip()})")
        for event, default, ref in BAD_REFS:
            rc, got, _ = bash_e(script, d, clean_env(d, EVENT=event, REF=ref, DEFAULT=default))
            if rc == 0 or got:
                out.append(f"group step: accepted event {event!r}, default {default!r}, ref {ref!r}: exit {rc}, {got}")
        if sorted(os.listdir(d)):
            out.append(f"group step: a ref's text was executed: {os.listdir(d)}")
    return out


# ---- the leak check's base and head, against real git ---------------------------------------------------------------------

NOREPLY = "@".join(("t", "users.noreply." + "github.com"))      # in parts: no file holds an address that a rule would find


def git(cwd, *args):
    r = subprocess.run([GIT, "-c", "core.hooksPath=/dev/null", "-c", "user.name=t", "-c", "user.email=" + NOREPLY, *args],
                       cwd=cwd, env=clean_env(cwd), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


@pytest.fixture(scope="module")
def origin(tmp_path_factory):
    """A stand-in for github.com/owner/name: main, PRs 6 and 7, and the merge groups the queue could make of them."""
    root = tmp_path_factory.mktemp("queue")
    o = root / "origin"
    o.mkdir()
    git(o, "init", "-q", "-b", "main")

    def commit(name, *parents):
        (o / name).write_text(name + "\n")
        git(o, "add", name)
        return git(o, "commit-tree", git(o, "write-tree"), *(x for p in parents for x in ("-p", p)), "-m", name)
    old = commit("old")
    main = commit("main", old)
    pr6, pr7 = commit("pr6", old), commit("pr7", old)
    one = commit("one", main, pr7)                  # what the queue makes of PR 7 alone
    first = commit("first", main, pr6)
    heads = {"one": one, "two": commit("two", first, pr7), "squash": commit("squash", main), "rebase": commit("rebase", commit("r1", main)),
             "swapped": commit("swapped", pr7, main), "other-pr": first, "octopus": commit("octopus", main, pr7, pr6),
             "pr-only": pr7, "extra": commit("extra", one)}
    git(o, "update-ref", "refs/heads/main", main)
    git(o, "update-ref", "refs/pull/6/head", pr6)
    git(o, "update-ref", "refs/pull/7/head", pr7)
    for name, sha in heads.items():
        git(o, "update-ref", f"refs/heads/gh-readonly-queue/{name}", sha)
    git(root, "clone", "-q", "--no-hardlinks", str(o), "work")
    return {"root": root, "url": o.as_uri(), "work": root / "work", "main": main, "old": old, "first": first, "heads": heads}


def github_env(origin, **extra):
    """git's own `insteadOf`, so the step's `https://github.com/owner/name.git` is the stand-in; no other address is allowed."""
    return clean_env(origin["root"], REPO="owner/name", GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"url.{origin['url']}.insteadOf",
                     GIT_CONFIG_VALUE_0="https://github.com/owner/name.git", **extra)


def base_step_faults(script, origin):
    out = []
    for name, sha, want in [("main's tip", origin["main"], True), ("an older main commit", origin["old"], False),
                            ("another queued group's head", origin["first"], False), ("no base", "", False), ("a branch name", "main", False)]:
        rc, _, log = bash_e(script, origin["root"], github_env(origin, BASE_SHA=sha, DEFAULT="main"))
        if (rc == 0) is not want:
            out.append(f"base step: {name} gave exit {rc} ({log.strip()})")
    rc, _, _ = bash_e(script, origin["root"], {**github_env(origin, BASE_SHA=origin["main"], DEFAULT="main"), "REPO": "owner/unreachable"})
    if rc == 0:
        out.append("base step: passed with no answer from the server")
    return out


def fetch_step_faults(script, origin):
    out, work, main, heads = [], origin["work"], origin["main"], origin["heads"]

    def run(head, base=main, at=main, group=None, number="7"):
        git(work, "checkout", "-q", "--detach", at)
        return bash_e(script, work, github_env(origin, NUMBER=number, BASE_SHA=base, HEAD_SHA=head, REF=f"refs/heads/gh-readonly-queue/{group}"))
    rc, _, log = run(heads["one"], group="one")
    if rc != 0:
        out.append(f"fetch step: one PR merged onto main gave exit {rc} ({log.strip()})")
    for name in ("two", "squash", "rebase", "swapped", "other-pr", "octopus", "pr-only", "extra"):
        if run(heads[name], group=name)[0] == 0:
            out.append(f"fetch step: accepted a group head that is not one merge of PR 7 onto main: {name}")
    for name, kw in {"a head that is not the queue branch's": {"head": heads["one"], "group": "extra"}, "no head": {"head": "", "group": "one"},
                     "a missing queue branch": {"head": heads["one"], "group": "gone"}, "a missing PR": {"head": heads["one"], "group": "one", "number": "8"},
                     "a checkout that is not the base": {"head": heads["one"], "group": "one", "at": heads["one"]}}.items():
        if run(**kw)[0] == 0:
            out.append(f"fetch step: accepted {name}")
    return out


# ---- the whole judgement --------------------------------------------------------------------------------------------------

def advisory_violations(wf):
    jobs = wf["jobs"]
    adv = [k for k, j in jobs.items() if "advisory" in k]
    if adv != ["render-x86-advisory"]:
        return [f"expected exactly one advisory job render-x86-advisory, found {adv}"]
    out = [f"job {k} needs the advisory job" for k, j in jobs.items() if "render-x86-advisory" in needs(j)]
    a = jobs["render-x86-advisory"]
    if a.get("if") != ON_PR:
        out.append("the advisory job does not run on pull_request only")
    if a.get("continue-on-error") is not True:
        out.append("the advisory job lacks job-level continue-on-error: true")
    uploads = [s for s in a["steps"] if str(s.get("uses", "")).startswith("actions/upload-artifact")]
    if not uploads or "!cancelled()" not in str(uploads[0].get("if", "")):
        out.append("the advisory job does not always upload its artifacts")
    if not any("ADVISORY FAIL" in str(s.get("run", "")) for s in a["steps"]):
        out.append("the advisory job prints no ADVISORY FAIL summary")
    return out


def shape_violations(wf):
    """Anything that could change what a step does without changing the step: a key, shell, environment, action or checkout."""
    out = []

    def rule(ok, msg):
        if not ok:
            out.append(msg)
    rule(set(wf) <= WORKFLOW_KEYS, f"the workflow sets {sorted(map(str, set(wf) - WORKFLOW_KEYS))}")
    rule(wf.get("concurrency") == CONCURRENCY, f"concurrency is {wf.get('concurrency')}")
    for k, j in wf["jobs"].items():
        extra = set(j) - JOB_KEYS - ({"continue-on-error"} if k == ADVISORY else set()) - ({"concurrency"} if k == "macos" else set())
        rule(not extra, f"job {k} sets {sorted(extra)}")
        rule(j.get("concurrency") == (MAC_CONCURRENCY if k == "macos" else None), f"job {k} concurrency is {j.get('concurrency')}")
        rule(j.get("name") == ("render (x86_64, advisory)" if k == ADVISORY else k), f"job {k} is named {j.get('name')!r}")
        rule(j.get("runs-on") == RUNS_ON.get(k), f"job {k} runs on {j.get('runs-on')}")
        perms = {"contents": "read", **({"pull-requests": "read"} if k == "merge-gate" else {})}
        rule(j.get("permissions") == perms, f"job {k} permissions are {j.get('permissions')}")
        rule(j.get("env") == JOB_ENV.get(k), f"job {k} env is {j.get('env')}")
        rule(isinstance(j.get("timeout-minutes"), int), f"job {k} has no timeout-minutes")
        rule(j.get("timeout-minutes") == MINUTES.get(k, j.get("timeout-minutes")), f"job {k} may run {j.get('timeout-minutes')} minutes")
        for s in j["steps"]:
            what = f"job {k}, step {s.get('name') or s.get('uses')!r}"
            rule(set(s) <= STEP_KEYS, f"{what} sets {sorted(set(s) - STEP_KEYS)}")
            rule(s.get("shell") in SHELLS, f"{what} has the shell {s.get('shell')!r}")
            rule("env" not in s or (k, s.get("id")) in STEP_ENV or k == ADVISORY, f"{what} has an env")
            listed = (None, CHECKOUT, UPLOAD, *((SETUP_PYTHON,) if k == "composebus-pythons" else ()))  # it changes which `python3` a step runs
            rule(s.get("uses") in listed, f"{what} uses an action or version that is not listed here")
            if s.get("uses") == CHECKOUT:
                options = {x: v for x, v in s["with"].items() if x != "ref"}
                want = {"persist-credentials": False, **({} if k in NO_HISTORY else {"fetch-depth": 0})}
                rule(options == want, f"{what} checks out with {options}")
    return out


def other_file_violations(name, text):
    """A workflow file that is not merge-queue.yml: it may not report as `merge-gate`, reach the self-hosted runner, or run with
    the base's token on a fork's pull request. Runners and names must be written out: an expression could hide one of these."""
    wf = yaml.safe_load(text)
    on, out = wf.get("on", wf.get(True)), []
    if "pull_request_target" in ([on] if isinstance(on, str) else list(on)):
        out.append(f"{name} starts on pull_request_target")
    for k, j in wf["jobs"].items():
        title = str(j.get("name", k))
        if "merge-gate" in (k, title.strip()) or "${{" in title:
            out.append(f"{name}: job {k} is named {title!r}")
        if j.get("runs-on") not in ("ubuntu-latest", "ubuntu-24.04", "ubuntu-24.04-arm"):
            out.append(f"{name}: job {k} runs on {j.get('runs-on')}")
    return out


def once(origin, faults, script):
    """``faults(script, origin)``, run once for each different script."""
    key = (faults.__name__, script)
    if key not in origin:
        origin[key] = faults(script, origin)
    return origin[key]


def violations(text, origin):
    wf = yaml.safe_load(text)
    jobs, out = wf["jobs"], []

    def rule(ok, msg):
        if not ok:
            out.append(msg)
    out += shape_violations(wf)
    on = wf.get("on", wf.get(True))  # YAML 1.1 reads the key `on` as true
    rule(on == {"pull_request": None, "merge_group": {"types": ["checks_requested"]}}, f"triggers are {on}")
    rule(wf.get("permissions") == {}, "the top-level permissions are not empty")
    rule(sorted(jobs) == sorted([*HOSTED, ADVISORY, "leakcheck", "merge-gate"]), f"jobs are {sorted(jobs)}")
    for k, j in jobs.items():
        for s in j["steps"]:
            rule("${{" not in str(s.get("run", "")), f"job {k}: an expression inside a shell line: {s.get('name')}")
        checkouts = [s["with"].get("ref") for s in j["steps"] if str(s.get("uses", "")).startswith("actions/checkout")]
        want = BASE if k in ("leakcheck", "merge-gate") else EVENT_HEAD
        rule(checkouts == [want], f"job {k} checks out {checkouts}, not {want}")
    secrets = re.findall(r"secrets\s*[.\[]\s*['\"]?(\w*)", text)
    rule(secrets == ["GITHUB_TOKEN"] and "github.token" not in text, f"secrets read: {secrets}")
    for k in (k for k in HOSTED if k in jobs):  # a job that is missing is reported by the list of jobs above
        rule(jobs[k].get("if") == (MAC_IF if k == "macos" else None) and not needs(jobs[k]),
             f"job {k} runs if {jobs[k].get('if')!r}" if k == "macos" else f"job {k} does not run on both events")
        out += hosted_job_faults(k, jobs[k])
    out += own_step_faults(jobs)
    pythons = [s.get("with") for s in jobs.get("composebus-pythons", {"steps": []})["steps"] if s.get("uses") == SETUP_PYTHON]
    rule(pythons == [{"python-version": v} for v in PYTHONS], f"composebus-pythons sets up {pythons}, not Python {' and '.join(PYTHONS)}")
    out += advisory_violations(wf)

    leak, gate = jobs["leakcheck"], jobs["merge-gate"]
    rule(leak.get("if") == ON_GROUP, f"leakcheck runs if {leak.get('if')!r}, not on merge_group only")
    rule(leak.get("outputs") == {"number": NUMBER, "pr_text_sha256": "${{ steps.scan.outputs.pr_text_sha256 }}"}, "leakcheck's outputs changed")
    order = [s.get("id") or s.get("uses", "").split("@")[0] for s in leak["steps"]]
    rule(order == ["group", "base", "actions/checkout", "fetch", "scan"], f"leakcheck's steps are {order}")
    rule(not any("if" in s or "shell" in s for s in leak["steps"]), "a leakcheck step is conditional or sets a shell")
    rule(step(leak, "scan").get("run") == SCAN, "leakcheck's scan is not main's queue_leakcheck.py over the group's head")
    rule(gate.get("name") == "merge-gate" and str(gate.get("if")) == "always()", f"merge-gate: name {gate.get('name')!r}, if {gate.get('if')!r}")
    rule(sorted(needs(gate)) == sorted([*HOSTED, "leakcheck"]), f"merge-gate needs {needs(gate)}")
    rule([(s.get("id"), s.get("if")) for s in gate["steps"]] == [(None, ON_GROUP), ("text", ON_GROUP), ("decide", None)],
         "merge-gate's steps or their conditions changed")
    for (job, sid), env in STEP_ENV.items():
        got = step(jobs[job], sid).get("env")
        rule(got == env, f"{job}/{sid} env is {got}")

    got = passing(step(gate, "decide").get("run", "exit 1"))
    rule(got == ALLOWED, f"merge-gate's decision: {len(got - ALLOWED)} combination(s) wrongly green, e.g. {sorted(got - ALLOWED)[:2]}; "
                         f"{len(ALLOWED - got)} wrongly red (counted over the slices of GRID that were run)")
    out += group_step_faults(step(leak, "group").get("run", "exit 1"))
    out += once(origin, base_step_faults, step(leak, "base").get("run", "exit 1"))
    out += once(origin, fetch_step_faults, step(leak, "fetch").get("run", "exit 1"))
    return out


def test_the_workflow_has_no_violation(origin):
    assert violations(WORKFLOW.read_text(encoding="utf-8"), origin) == []


def test_the_other_workflow_files_have_no_violation():
    files = [f for f in WORKFLOW.parent.iterdir() if f.suffix in (".yml", ".yaml") and f != WORKFLOW]
    assert [v for f in files for v in other_file_violations(f.name, f.read_text(encoding="utf-8"))] == []


OTHER = "name: z\non: pull_request\njobs:\n  x:\n    runs-on: ubuntu-latest\n    steps:\n      - run: 'true'\n"


@pytest.mark.parametrize("old,new,must_say", [
    ("  x:\n", "  merge-gate:\n", "is named 'merge-gate'"),
    ("  x:\n", "  x:\n    name: merge-gate\n", "is named 'merge-gate'"),
    ("  x:\n", "  x:\n    name: ${{ matrix.n }}\n", "is named '${{ matrix.n }}'"),
    ("ubuntu-latest", "[self-hosted, macOS, composeio-private-vocab]", "runs on ['self-hosted'"),
    ("ubuntu-latest", "composeio-private-vocab", "runs on composeio-private-vocab"),
    ("ubuntu-latest", "{group: default}", "runs on {'group'"),
    ("ubuntu-latest", "${{ matrix.n }}", "runs on ${{"),
    ("on: pull_request\n", "on: pull_request_target\n", "pull_request_target"),
    ("on: pull_request\n", "on: [push, pull_request_target]\n", "pull_request_target"),
    ("on: pull_request\n", "on:\n  pull_request_target:\n    types: [opened]\n", "pull_request_target"),
])
def test_NEG_a_fault_in_another_workflow_file_is_caught(old, new, must_say):
    assert other_file_violations("z.yml", OTHER) == []
    found = other_file_violations("z.yml", plant(OTHER, old, new))
    assert len(found) == 1 and must_say in found[0], found


@pytest.mark.parametrize("decide,wrongly_green,wrongly_red", [("exit 0", len(GRID) - len(ALLOWED), 0), ("exit 1", 0, len(ALLOWED))])
def test_passing_judges_a_step_that_is_always_green_or_always_red_by_the_whole_of_its_slice(decide, wrongly_green, wrongly_red):
    """A step that differs from ALLOWED is shown by the first slice, and the combinations of the slices not run count as allowed's."""
    got = passing(decide)
    part = GRID[0::SLICES]
    assert len(got - ALLOWED) == (len([c for c in part if c not in ALLOWED]) if wrongly_green else 0)
    assert len(ALLOWED - got) == (len([c for c in part if c in ALLOWED]) if wrongly_red else 0)
    assert got != ALLOWED


def test_the_grid_has_every_one_or_two_results_that_are_not_success():
    for event in ("pull_request", "merge_group"):
        results = [r for r in itertools.product(RESULTS, repeat=JOBS + 1) if 1 <= len(r) - r.count("success") <= 2]
        assert len(results) == 4 * (JOBS + 1) + 16 * (JOBS + 1) * JOBS // 2
        assert {(event, *r, "true", mode) for r in results for mode in ("hosted", "self-hosted")} <= set(GRID)


# (name, text to replace, replacement, what the caught violation must say)
FAULTS = [
    ("skipped leakcheck accepted on merge_group", '[ "$LEAK" = success ] && [ "$TEXT_SAME" = true ]', '[ "$LEAK" != failure ] && [ "$TEXT_SAME" = true ]', "wrongly green"),
    ("changed PR text accepted", '[ "$LEAK" = success ] && [ "$TEXT_SAME" = true ]', '[ "$LEAK" = success ]', "wrongly green"),
    ("suite not read", '[ "$SUITE" = success ] && [ "$COMPOSEBUS"', '[ "$COMPOSEBUS"', "wrongly green"),
    ("composebus-pythons not read", '[ "$COMPOSEBUS" = success ] && ', "", "wrongly green"),
    ("a skipped composebus-pythons accepted", '[ "$COMPOSEBUS" = success ]', '[ "$COMPOSEBUS" != failure ]', "wrongly green"),
    ("a cancelled composebus-pythons accepted", '[ "$COMPOSEBUS" = success ]', '[[ "$COMPOSEBUS" = success || "$COMPOSEBUS" = cancelled ]]', "wrongly green"),
    ("composebus-pythons dropped from needs", "needs: [suite, composebus-pythons, render", "needs: [suite, render", "merge-gate needs"),
    ("the gate reads suite for composebus-pythons", "COMPOSEBUS: ${{ needs.composebus-pythons.result }}", "COMPOSEBUS: ${{ needs.suite.result }}", "merge-gate/decide env"),
    ("render not read", '[ "$RENDER" = success ] && ', "", "wrongly green"),
    ("python not read", '[ "$PYTHON" = success ] && ', "", "wrongly green"),
    ("plugins not read", ' && [ "$PLUGINS" = success ]', "", "wrongly green"),
    ("limits not read", ' && [ "$LIMITS" = success ]', "", "wrongly green"),
    ("a skipped limits accepted", '[ "$LIMITS" = success ]', '[ "$LIMITS" != failure ]', "wrongly green"),
    ("a cancelled limits accepted", '[ "$LIMITS" = success ]', '[[ "$LIMITS" = success || "$LIMITS" = cancelled ]]', "wrongly green"),
    ("a failed limits accepted", '[ "$LIMITS" = success ]', '[ "$LIMITS" != skipped ]', "wrongly green"),
    ("a skipped plugins accepted", '[ "$PLUGINS" = success ]', '[ "$PLUGINS" != failure ]', "wrongly green"),
    ("macos not read on a pull request", '[ "$MACOS" = "$macos_on_pr" ] && ', "", "wrongly green"),
    ("macos not read on merge_group", '[ "$MACOS" = success ] && ', "", "wrongly green"),
    ("a skipped macos accepted on merge_group", '[ "$MACOS" = success ]', '[ "$MACOS" != failure ]', "wrongly green"),
    ("a macos that ran accepted on a pull request when self-hosted", "macos_on_pr=skipped", "macos_on_pr=success", "wrongly green"),
    ("a skipped macos accepted on a pull request when hosted", "macos_on_pr=success\n", "macos_on_pr=skipped\n", "wrongly green"),
    ("any value of the variable reads as self-hosted", '= self-hosted ]; then macos_on_pr', '!= hosted ]; then macos_on_pr', "wrongly green"),
    ("the variable is read case-sensitively", '| tr A-Z a-z)', ')', "wrongly green"),
    ("the gate reads another variable", "MACOS_RUNNER: ${{ vars.QUEUE_MACOS_RUNNER }}", "MACOS_RUNNER: ${{ vars.OTHER }}", "merge-gate/decide env"),
    ("the test jobs not read on merge_group", '[ "$tests" = GREEN ] && [ "$MACOS" = success ] && [ "$LEAK" = success ]', '[ "$MACOS" = success ] && [ "$LEAK" = success ]', "wrongly green"),
    ("any event judged as pull_request", "            pull_request)\n", "            *)\n", "wrongly green"),
    ("the verdict is printed, not returned", '          test "$verdict" = GREEN\n', "", "wrongly green"),
    ("leakcheck dropped from needs", ", leakcheck]", "]", "merge-gate needs"),
    ("the advisory job in needs", ", leakcheck]", ", leakcheck, render-x86-advisory]", "needs the advisory job"),
    ("python dropped from needs", "render, python, plugins", "render, plugins", "merge-gate needs"),
    ("macos dropped from needs", "limits, macos, leakcheck]", "limits, leakcheck]", "merge-gate needs"),
    ("plugins dropped from needs", "python, plugins, limits", "python, limits", "merge-gate needs"),
    ("limits dropped from needs", "plugins, limits, macos, leakcheck]", "plugins, macos, leakcheck]", "merge-gate needs"),
    ("the gate can be skipped (GitHub reads that as passed)", "if: always()", "if: success()", "merge-gate: name"),
    ("the gate reads the wrong job", "LEAK: ${{ needs.leakcheck.result }}", "LEAK: ${{ needs.suite.result }}", "merge-gate/decide env"),
    ("the gate reads suite for plugins", "PLUGINS: ${{ needs.plugins.result }}", "PLUGINS: ${{ needs.suite.result }}", "merge-gate/decide env"),
    ("the gate reads suite for limits", "LIMITS: ${{ needs.limits.result }}", "LIMITS: ${{ needs.suite.result }}", "merge-gate/decide env"),
    ("leakcheck's failure reads as success", "    name: leakcheck\n", "    name: leakcheck\n    continue-on-error: true\n", "continue-on-error"),
    ("leakcheck runs on pull_request too", f"    name: leakcheck\n    if: {ON_GROUP}\n", "    name: leakcheck\n", "not on merge_group only"),
    ("the event check removed", '          if [ "$EVENT" != merge_group ]; then refuse "the event is not merge_group"; fi\n', "", "accepted event 'push'"),
    ("the ref check removed", '          if [ "$rest" = "$REF" ]; then refuse "the ref is not under the default branch\'s merge queue"; fi\n', "", "group step: accepted"),
    ("a loose PR number", "shape='^pr-([1-9][0-9]{0,8})-[0-9a-f]{40}$'", "shape='^pr-(.+)-'", "group step: accepted"),
    ("the ref evaluated as shell", 'rest="${REF#"$prefix"}"', 'eval "rest=${REF#"$prefix"}"', "a ref's text was executed"),
    ("leakcheck checks out the head in place of the base", f"          ref: {BASE}\n          persist-credentials: false\n          fetch-depth: 0\n",
     f"          ref: {HEAD}\n          persist-credentials: false\n          fetch-depth: 0\n", "job leakcheck checks out"),
    ("the base need not be main's tip", 'if [ "$tip" != "$BASE_SHA" ]; then', 'if [ -z "$tip" ]; then', "another queued group's head"),
    ("no answer from the server accepted", 'if [ "$tip" != "$BASE_SHA" ]; then', 'if [ -n "$tip" ] && [ "$tip" != "$BASE_SHA" ]; then', "no answer from the server"),
    ("the workflow's default shell never runs a step", "permissions: {}\n", "permissions: {}\ndefaults:\n  run:\n    shell: 'true {0}'\n", "the workflow sets ['defaults']"),
    ("another vocabulary through the workflow's env", "permissions: {}\n", "permissions: {}\nenv:\n  COMPOSEIO_LEAKCHECK_PRIVATE: /tmp/x\n", "the workflow sets ['env']"),
    ("merge group runs cancel each other", "cancel-in-progress: ${{ github.event_name == 'pull_request' }}", "cancel-in-progress: true", "concurrency is"),
    ("one concurrency group for everything", "group: merge-queue-${{ github.event.pull_request.number || github.ref }}", "group: merge-queue", "concurrency is"),
    ("the group may hold two PRs", 'if [ "$(git rev-list --parents -n 1 "$HEAD_SHA")" != "$HEAD_SHA $BASE_SHA $(git rev-parse refs/leakcheck/pr)" ]; then',
     "if false; then", "not one merge of PR 7 onto main: two"),
    ("the fetched head is not the event's", 'if [ "$(git rev-parse refs/leakcheck/group)" != "$HEAD_SHA" ]; then', "if false; then", "accepted a head that is not"),
    ("suite on the self-hosted runner", "    name: suite\n    runs-on: ubuntu-latest\n", "    name: suite\n    runs-on: [self-hosted, macOS, composeio-private-vocab]\n", "job suite runs on"),
    ("pull_request_target comes back", "on:\n  pull_request:\n", "on:\n  pull_request_target:\n  pull_request:\n", "triggers are"),
    ("workflow_dispatch comes back", "on:\n  pull_request:\n", "on:\n  workflow_dispatch:\n  pull_request:\n", "triggers are"),
    ("a write permission", "      pull-requests: read\n", "      pull-requests: read\n      statuses: write\n", "permissions are"),
    ("the event's text in a shell line", 'echo "leakcheck: REFUSED: the event names no base commit"', 'echo "${{ github.event.merge_group.head_commit.message }}"', "an expression inside a shell line"),
    ("a token on the self-hosted runner", "          RUNNER_PRECONDITIONS: ", "          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}\n          RUNNER_PRECONDITIONS: ", "secrets read"),
]


CHECKOUT_OPTIONS = "          persist-credentials: false\n          fetch-depth: 0\n"
PIPE_EXIT = '; exit "${PIPESTATUS[0]}"\n'
# (job, name, text to replace in that job, replacement, what the caught violation must say)
JOB_FAULTS = [
    ("merge-gate", "the job's default shell never runs a step", "    timeout-minutes: 5\n", "    timeout-minutes: 5\n    defaults:\n      run:\n        shell: 'true {0}'\n", "job merge-gate sets ['defaults']"),
    ("merge-gate", "the deciding step's shell never runs it", "      - id: decide\n", "      - id: decide\n        shell: 'true {0}'\n", "has the shell 'true {0}'"),
    ("merge-gate", "a matrix changes the check's name", "    timeout-minutes: 5\n", "    timeout-minutes: 5\n    strategy:\n      matrix:\n        x: [1]\n", "job merge-gate sets ['strategy']"),
    (ADVISORY, "a second job named merge-gate", "    name: render (x86_64, advisory)\n", "    name: merge-gate\n", "job render-x86-advisory is named 'merge-gate'"),
    ("leakcheck", "another vocabulary through the job's env", "    timeout-minutes: 15\n", "    timeout-minutes: 15\n    env:\n      COMPOSEIO_LEAKCHECK_PRIVATE: /tmp/x\n", "job leakcheck env is"),
    ("leakcheck", "the checkout is another repository", CHECKOUT_OPTIONS, CHECKOUT_OPTIONS + "          repository: someone/else\n", "checks out with"),
    ("leakcheck", "the checkout takes submodules", CHECKOUT_OPTIONS, CHECKOUT_OPTIONS + "          submodules: recursive\n", "checks out with"),
    ("leakcheck", "the checkout action at an unknown commit", CHECKOUT, "actions/checkout@" + "0" * 40, "not listed here"),
    ("suite", "it tests another commit than the event's", f"          ref: {EVENT_HEAD}\n", f"          ref: {BASE}\n", "job suite checks out"),
    ("suite", "a failing pytest is swallowed", "-p no:cacheprovider tests\n", "-p no:cacheprovider tests || true\n", "green although this failed"),
    ("suite", "the composebus tests are not run", ' && "$RUNNER_TEMP/venv/bin/python" -m pytest -q -p no:cacheprovider tests\n', "\n", "job suite runs"),
    ("suite", "the tests of this workflow are not run", " \\\n            --import-mode=importlib tests/test_listen_register.py tests/test_composeserver_backup.py tests/test_merge_queue_render_gating.py\n", " --version\n", "job suite runs"),
    ("suite", "the tests of the leak check's re-read are not run", " \\\n            --import-mode=importlib tests/test_queue_leakcheck_reread.py\n", " --version\n", "job suite runs"),
    ("suite", "a failing test of the leak check's re-read is swallowed", " tests/test_queue_leakcheck_reread.py\n", " tests/test_queue_leakcheck_reread.py || true\n", "green although this failed"),
    ("suite", "the register of listeners is not run", " tests/test_listen_register.py", "", "job suite runs"),
    ("suite", "the negative control is not run", "python3 -I tests/leakcheck/negative_control.py --synthetic", "echo skipped", "job suite runs"),
    ("suite", "a container runs the steps", "    timeout-minutes: 15\n", "    timeout-minutes: 15\n    container: someone/image\n", "job suite sets ['container']"),
    ("composebus-pythons", "Python 3.11 is not set up", 'python-version: "3.11"', 'python-version: "3.12"', "sets up"),
    ("composebus-pythons", "Python 3.10 is not set up", 'python-version: "3.10"', 'python-version: "3.12"', "sets up"),
    ("composebus-pythons", "setup-python is not pinned by commit", "actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065 # v5.6.0\n        with:\n          python-version: \"3.10\"",
     "actions/setup-python@v5\n        with:\n          python-version: \"3.10\"", "not listed here"),
    ("composebus-pythons", "the 3.11 leg runs the tests on another Python", "python3.11 -m venv", "python3.12 -m venv", "job composebus-pythons runs"),
    ("composebus-pythons", "the 3.10 leg runs the tests on another Python", "python3.10 -m venv", "python3 -m venv", "job composebus-pythons runs"),
    ("composebus-pythons", "the 3.11 leg does not check its version", "          \"$RUNNER_TEMP/venv-3.11/bin/python\" -c 'import sys; assert sys.version_info[:2] == (3, 11), sys.version'\n", "", "job composebus-pythons runs"),
    ("composebus-pythons", "the 3.10 leg does not check its version", "          \"$RUNNER_TEMP/venv-3.10/bin/python\" -c 'import sys; assert sys.version_info[:2] == (3, 10), sys.version'\n", "", "job composebus-pythons runs"),
    ("composebus-pythons", "the 3.11 tests are not run", ' -p no:cacheprovider tests 2>&1 | tee "$RUNNER_TEMP/composebus-out/python-3.11.txt"', ' -p no:cacheprovider --version 2>&1 | tee "$RUNNER_TEMP/composebus-out/python-3.11.txt"', "job composebus-pythons runs"),
    ("composebus-pythons", "the 3.11 leg runs pytest from the 3.10 environment", '"$RUNNER_TEMP/venv-3.11/bin/python" -m pytest', '"$RUNNER_TEMP/venv-3.10/bin/python" -m pytest', "job composebus-pythons runs"),
    ("composebus-pythons", "the 3.10 leg runs pytest from the 3.11 environment", '"$RUNNER_TEMP/venv-3.10/bin/python" -m pytest', '"$RUNNER_TEMP/venv-3.11/bin/python" -m pytest', "job composebus-pythons runs"),
    ("composebus-pythons", "the 3.11 leg installs into the 3.10 environment", '"$RUNNER_TEMP/venv-3.11/bin/pip" install', '"$RUNNER_TEMP/venv-3.10/bin/pip" install', "job composebus-pythons runs"),
    ("composebus-pythons", "the 3.10 leg installs into the 3.11 environment", '"$RUNNER_TEMP/venv-3.10/bin/pip" install', '"$RUNNER_TEMP/venv-3.11/bin/pip" install', "job composebus-pythons runs"),
    ("composebus-pythons", "the 3.11 leg checks the version of the 3.10 environment", '"$RUNNER_TEMP/venv-3.11/bin/python" -c', '"$RUNNER_TEMP/venv-3.10/bin/python" -c', "job composebus-pythons runs"),
    ("composebus-pythons", "the log check runs after a failed step", "each (pytest is green when every test was skipped)\n", "each (pytest is green when every test was skipped)\n        if: ${{ !cancelled() }}\n", "says that no test passed"),
    ("composebus-pythons", "a failing 3.11 pytest is swallowed", 'python-3.11.txt"; exit "${PIPESTATUS[0]}"', 'python-3.11.txt"; exit 0', "own exit code is not the step's"),
    ("composebus-pythons", "a failing 3.10 pytest is swallowed", 'python-3.10.txt"; exit "${PIPESTATUS[0]}"', 'python-3.10.txt" || true; exit "${PIPESTATUS[0]}"', "green although this failed"),
    ("composebus-pythons", "the 3.11 leg only after a green 3.10 leg", "shows both results.\n        if: ${{ !cancelled() }}\n", "x\n        if: ${{ success() }}\n", "it runs only if"),
    ("composebus-pythons", "no test needs to pass on 3.11", '|| { echo "composebus-pythons: no test passed on Python 3.11"; exit 1; }', "|| true", "green when composebus-out/python-3.11.txt says"),
    ("composebus-pythons", "no test needs to pass on 3.10", '|| { echo "composebus-pythons: no test passed on Python 3.10"; exit 1; }', "|| true", "green when composebus-out/python-3.10.txt says"),
    ("composebus-pythons", "it does not run on a merge group", "    name: composebus-pythons\n    runs-on", f"    name: composebus-pythons\n    if: {ON_PR}\n    runs-on", "job composebus-pythons does not run on both events"),
    ("composebus-pythons", "its failure reads as success", "    name: composebus-pythons\n    runs-on", "    name: composebus-pythons\n    continue-on-error: true\n    runs-on", "continue-on-error"),
    ("composebus-pythons", "a moving runner label", "runs-on: ubuntu-24.04", "runs-on: ubuntu-latest", "job composebus-pythons runs on ubuntu-latest"),
    ("composebus-pythons", "another package index", "venv-3.11/bin/pip\" install --quiet \"./python/composebus[test]\"", "venv-3.11/bin/pip\" install --quiet --extra-index-url https://example.invalid \"./python/composebus[test]\"", "job composebus-pythons runs"),
    ("suite", "setup-python is added to the suite's job", CHECKOUT_OPTIONS, CHECKOUT_OPTIONS + f"      - uses: {SETUP_PYTHON}\n        with:\n          python-version: \"3.12\"\n", "not listed here"),
    ("limits", "setup-python is added to the limits job", CHECKOUT_OPTIONS, CHECKOUT_OPTIONS + f"      - uses: {SETUP_PYTHON}\n        with:\n          python-version: \"3.12\"\n", "not listed here"),
    ("macos", "setup-python is added to the macos job", CHECKOUT_OPTIONS, CHECKOUT_OPTIONS + f"      - uses: {SETUP_PYTHON}\n        with:\n          python-version: \"3.12\"\n", "not listed here"),
    (ADVISORY, "setup-python is added to the advisory render job", CHECKOUT_OPTIONS, CHECKOUT_OPTIONS + f"      - uses: {SETUP_PYTHON}\n        with:\n          python-version: \"3.12\"\n", "not listed here"),
    ("render", "the suite's exit code is dropped", 'render-suite.txt"' + PIPE_EXIT, 'render-suite.txt"\n', "own exit code is not the step's"),
    ("render", "the suite's exit code is dropped, without pipefail", 'render-suite.txt"' + PIPE_EXIT + "        shell: bash\n", 'render-suite.txt"\n', "green although this failed"),
    ("render", "the conformance check never runs", "shows both results.\n        if: ${{ !cancelled() }}\n", "shows both results.\n        if: ${{ failure() }}\n", "it runs only if"),
    ("render", "another platform's golden accepted", '|| { echo "render: the ratified platform golden was not the one compared"; exit 1; }', "|| true", "green when render-out/conformance-verify.txt says '# platform key"),
    ("python", "its exit code is dropped, without pipefail", PIPE_EXIT + "        shell: bash\n", "\n", "green although this failed"),
    ("python", "the folder left out is too large", "--ignore=tests/render", "--ignore=tests", "job python runs"),
    ("python", "no limit for one test", "-o faulthandler_exit_on_timeout=true ", "", "job python runs"),
    ("python", "skips are not printed", "pytest -q -rfEs -p no:cacheprovider tests --", "pytest -q -p no:cacheprovider tests --", "job python runs"),
    ("python", "a listener that is open is swallowed", "tests/test_listen_on_this_machine.py\n", "tests/test_listen_on_this_machine.py || true\n", "green although this failed"),
    ("python", "the listeners are not started", "-p no:cacheprovider tests/test_listen_on_this_machine.py", "--version", "job python runs"),
    ("python", "another skia-python than the render job's", f"skia-python=={SKIA}", "skia-python==144.0", "job python runs"),
    ("python", "only failed tests are swallowed", '-junit.xml" 2>&1', '-junit.xml" 2>&1 || test $? = 1', "green although this failed (exit 1): python: RT/venv/bin/python -m pytest"),
    ("python", "pytest takes options from the step's environment", '          mkdir -p "$RUNNER_TEMP/python-out"\n', '          export PYTEST_ADDOPTS=--collect-only; mkdir -p "$RUNNER_TEMP/python-out"\n', "job python runs ['python: PYTEST_ADDOPTS=--collect-only"),
    ("python", "pytest takes options from an earlier step", "          sudo apt-get update\n", '          echo "PYTEST_ADDOPTS=-k version" >> "$GITHUB_ENV"\n          sudo apt-get update\n', "the environment of later steps"),
    ("python", "main's files over the change's", "          sudo apt-get update\n", "          git checkout -q origin/main -- python || true\n          sudo apt-get update\n", "job python runs ['git checkout"),
    ("python", "green when no test passed", '|| { echo "python: no test passed"; exit 1; }', "|| true", "green when python-out/python-suite.txt says '15 skipped in 3.00s'"),
    ("python", "factlattice from another owner", "github.com/BurnettZone/factlattice@", "github.com/someone-else/factlattice@", "job python runs"),
    ("python", "it does not run on a merge group", "    name: python\n", f"    name: python\n    if: {ON_PR}\n", "job python does not run on both events"),
    ("python", "it tests another commit than the event's", f"          ref: {EVENT_HEAD}\n", f"          ref: {BASE}\n", "job python checks out"),
    ("plugins", "a failing suite is swallowed", PIPE_EXIT, " || true\n", "green although this failed"),
    ("plugins", "a runner label that only looks hosted", "runs-on: ubuntu-24.04", "runs-on: ubuntu-private-box", "job plugins runs on ubuntu-private-box"),
    ("plugins", "more read permissions", "      contents: read\n", "      contents: read\n      packages: read\n", "job plugins permissions are"),
    ("plugins", "another package index", "pip\" install --quiet -e", "pip\" install --quiet --extra-index-url https://example.invalid -e", "job plugins runs"),
    ("plugins", "the check that a test passed is gone", """grep -qE '^[1-9][0-9]* passed.* in [0-9.]+s'""", "grep -q ''", "green when plugins-out"),
    ("plugins", "it runs one file", "compose_plugins/tests \\\n", "compose_plugins/tests/test_version.py \\\n", "job plugins runs"),
    ("plugins", "its failure reads as success", "    name: plugins\n", "    name: plugins\n    continue-on-error: true\n", "continue-on-error"),
    ("macos", "advisory only", "    name: macos\n", "    name: macos\n    continue-on-error: true\n", "continue-on-error"),
    ("macos", "it does not run on a merge group", f"    if: {MAC_IF}\n", f"    if: {ON_PR}\n", "job macos runs if"),
    ("macos", "it runs on a pull request in self-hosted mode", f"    if: {MAC_IF}\n", "", "job macos runs if"),
    ("macos", "it is skipped when hosted", f"    if: {MAC_IF}\n", f"    if: {ON_GROUP}\n", "job macos runs if"),
    ("macos", "the default is self-hosted", "vars.QUEUE_MACOS_RUNNER != 'self-hosted'\n", "vars.QUEUE_MACOS_RUNNER == 'hosted'\n", "job macos runs if"),
    ("macos", "a label that moves", "|| 'macos-15' }}", "|| 'macos-latest' }}", "job macos runs on"),
    ("macos", "a larger runner, which costs money", "|| 'macos-15' }}", "|| 'macos-15-xlarge' }}", "job macos runs on"),
    ("macos", "the default is self-hosted: unset reads as self-hosted", "vars.QUEUE_MACOS_RUNNER == 'self-hosted' && fromJSON", "vars.QUEUE_MACOS_RUNNER != 'hosted' && fromJSON", "job macos runs on"),
    ("macos", "a pull request reaches the self-hosted runner", "${{ github.event_name == 'merge_group' && vars.QUEUE_MACOS_RUNNER == 'self-hosted' && fromJSON", "${{ vars.QUEUE_MACOS_RUNNER == 'self-hosted' && fromJSON", "job macos runs on"),
    ("macos", "no limit to one job at a time on the self-hosted runner", "      group: ${{ github.event_name == 'merge_group' && vars.QUEUE_MACOS_RUNNER == 'self-hosted' && 'composeio-queue-mac' || format('macos-{0}', github.run_id) }}\n", "      group: ${{ format('macos-{0}', github.run_id) }}\n", "job macos concurrency is"),
    ("macos", "every macos job shares one group, so hosted runs queue behind each other", "|| format('macos-{0}', github.run_id) }}", "|| 'composeio-queue-mac' }}", "job macos concurrency is"),
    ("macos", "a running queue job is cancelled by the next", "      cancel-in-progress: false\n", "      cancel-in-progress: true\n", "job macos concurrency is"),
    ("macos", "another Python", "python3.13 -m venv", "python3 -m venv", "job macos runs"),
    ("macos", "the newest paho-mqtt", 'install --quiet "paho-mqtt==1.6.1"', 'install --quiet "paho-mqtt"', "job macos runs"),
    ("macos", "the versions are printed, not checked", "raise SystemExit(got != ", "print(got != ", "job macos runs"),
    ("macos", "the render tests are left out", "no:cacheprovider tests \\\n", "no:cacheprovider tests --ignore=tests/render \\\n", "job macos runs"),
    ("macos", "the plug-in suite only after a green first one", "PYTHONPATH as in `plugins`.\n        if: ${{ !cancelled() }}\n", "x\n        if: ${{ success() }}\n", "it runs only if"),
    ("macos", "one suite may pass no test", '|| { echo "macos: no test of python/compose_plugins/tests passed"; exit 1; }', "|| true", "green when macos-out/plugins-suite.txt says"),
    ("plugins", "no limit for the job", "    timeout-minutes: 45\n", "", "job plugins has no timeout-minutes"),
    ("macos", "the old limit of an hour for the two suites", "    timeout-minutes: 90\n", "    timeout-minutes: 60\n", "job macos may run 60 minutes"),
    ("limits", "it can be skipped", "    name: limits\n", f"    name: limits\n    if: {ON_PR}\n", "job limits does not run on both events"),
    ("limits", "its failure reads as success", "    name: limits\n", "    name: limits\n    continue-on-error: true\n", "continue-on-error"),
    ("limits", "its checking step can be skipped", "      - id: check\n", f"      - id: check\n        if: {ON_PR}\n", "job limits, step check sets ['if']"),
    ("limits", "its checking step runs in another shell", "      - id: check\n", "      - id: check\n        shell: bash\n", "job limits, step check sets ['shell']"),
    ("limits", "the checking step is another one", "      - id: check\n", "      - id: other\n", "limits/check env is None"),
    ("limits", "it compares with another base", f"BASE_SHA: {BASE}", f"BASE_SHA: {HEAD}", "limits/check env is"),
    ("limits", "it checks another commit than the event's", f"          ref: {EVENT_HEAD}\n", f"          ref: {BASE}\n", "job limits checks out"),
    ("limits", "a short history", "          fetch-depth: 0\n", "", "checks out with"),
    ("limits", "any ruff", "ruff==0.17.5 pytest", "ruff pytest", "job limits runs"),
    ("limits", "a module of the change can run as venv", "python3 -I -m venv", "python3 -m venv", "job limits runs"),
    ("limits", "a module of the change can run as pip", "-I -m pip", "-m pip", "job limits runs"),
    ("limits", "a module of the change can run as pytest", "-I -B -m pytest", "-B -m pytest", "job limits runs"),
    ("limits", "the tests of the job are not run", " tests/test_function_limits_gate.py\n", "\n", "job limits runs"),
    ("limits", "a failing test is swallowed", " tests/test_function_limits_gate.py\n", " tests/test_function_limits_gate.py || true\n", "green although this failed"),
    ("limits", "its checking step's failure reads as success", "      - id: check\n", "      - id: check\n        continue-on-error: true\n", "sets ['continue-on-error']"),
    ("limits", "another runner", "runs-on: ubuntu-24.04", "runs-on: ubuntu-latest", "job limits runs on ubuntu-latest"),
    ("limits", "a token", "      contents: read\n", "      contents: read\n      pull-requests: write\n", "job limits permissions are"),
]


@pytest.mark.parametrize("field", range(len(MACOS_IS) + 1))
def test_the_macos_job_refuses_another_machine_or_version(monkeypatch, capsys, field):
    """The check's own code, with each thing it reads set to what the job is for, and then one of them to something else."""
    seen = [x if i != field else x + "x" for i, x in enumerate(MACOS_IS)]
    skia, paho, mqtt = (types.ModuleType(n) for n in ("skia", "paho", "paho.mqtt"))
    skia.__version__, mqtt.__version__, paho.mqtt = seen[4], seen[5], mqtt
    for name, module in (("skia", skia), ("paho", paho), ("paho.mqtt", mqtt)):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(platform, "system", lambda: seen[0])
    monkeypatch.setattr(platform, "machine", lambda: seen[1])
    monkeypatch.setattr(platform, "python_version", lambda: "3.12.9" if field == 2 else "3.13.17")
    monkeypatch.setattr(unicodedata, "unidata_version", seen[3])
    with pytest.raises(SystemExit) as end:
        exec(MACOS_CHECKS[0].split(" -c ", 1)[1], {})
    assert bool(end.value.code) == (field < len(MACOS_IS))


def plant(text, old, new):
    assert text.count(old) == 1, "the fault was not planted: its text is not there exactly once"
    return text.replace(old, new)


@pytest.mark.parametrize("old,new,must_say", [f[1:] for f in FAULTS], ids=[f[0] for f in FAULTS])
def test_NEG_a_planted_fault_is_caught(origin, old, new, must_say):
    found = violations(plant(WORKFLOW.read_text(encoding="utf-8"), old, new), origin)
    assert any(must_say in v for v in found), found


def test_NEG_the_job_composebus_pythons_removed_is_caught(origin):
    parts = re.split(r"(?m)^(?=  [a-z][a-z0-9-]*:\n)", WORKFLOW.read_text(encoding="utf-8"))
    [i] = [n for n, part in enumerate(parts) if part.startswith("  composebus-pythons:\n")]
    found = violations("".join(parts[:i] + parts[i + 1:]), origin)
    assert any("jobs are" in v for v in found), found


@pytest.mark.parametrize("job,old,new,must_say", [(f[0], *f[2:]) for f in JOB_FAULTS], ids=[f"{f[0]}: {f[1]}" for f in JOB_FAULTS])
def test_NEG_a_fault_planted_in_one_job_is_caught(origin, job, old, new, must_say):
    parts = re.split(r"(?m)^(?=  [a-z][a-z0-9-]*:\n)", WORKFLOW.read_text(encoding="utf-8"))
    [i] = [n for n, part in enumerate(parts) if part.startswith(f"  {job}:\n")]
    parts[i] = plant(parts[i], old, new)
    found = violations("".join(parts), origin)
    assert any(must_say in v for v in found), found


# ---- tools/queue_leakcheck.py over a merge commit -------------------------------------------------------------------------

def _negative_control():
    spec = importlib.util.spec_from_file_location("_negctl_for_queue", REPO / "tests" / "leakcheck" / "negative_control.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("where,hit", [(None, None), ("change", "notes.txt:1"), ("pr-text", "pr-text.txt:3"), ("merge-message", "commit-messages.txt")])
def test_the_leak_check_reads_the_whole_merge_group(tmp_path, where, hit):
    """A PR merged onto main, scanned from main's checkout with a SYNTHETIC vocabulary. gitleaks and the negative control are
    stubbed here (they need a download and have their own tests); the term scan and its wiring are the real ones."""
    nc = _negative_control()
    term = nc.SYNTHETIC_VOCAB.splitlines()[1].split("\t")[1]
    text = {w: (f"names {term}" if w == where else "clean") for w in ("change", "pr-text", "merge-message")}
    private, repo = tmp_path / "private", tmp_path / "repo"
    private.mkdir()
    (private / "publish-vocabulary.tsv").write_text(nc.SYNTHETIC_VOCAB)
    (private / "disclosure-denylist.tsv").write_text(nc.SYNTHETIC_DENY)
    shutil.copytree(REPO / "tools", repo / "tools", ignore=shutil.ignore_patterns("__pycache__"))
    (repo / "tests" / "leakcheck").mkdir(parents=True)
    for stub in (repo / "tools" / "ci_gitleaks.py", repo / "tests" / "leakcheck" / "negative_control.py"):
        stub.write_text("raise SystemExit(0)\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "main")
    git(repo, "checkout", "-q", "-b", "change")
    (repo / "notes.txt").write_text(text["change"] + "\n")
    git(repo, "add", "notes.txt")
    git(repo, "commit", "-q", "-m", "a change")
    git(repo, "checkout", "-q", "main")
    tree = git(repo, "rev-parse", "change^{tree}")
    head = git(repo, "commit-tree", tree, "-p", "main", "-p", "change", "-m", f"Merge pull request #7\n\n{text['merge-message']}")
    (tmp_path / "pr.txt").write_text(f"title\n\n{text['pr-text']}\n")
    r = subprocess.run([shutil.which("python3"), "-I", str(repo / "tools" / "queue_leakcheck.py"), "--local-probe", "--head", head, "--pr-text",
                        str(tmp_path / "pr.txt"), "--private-dir", str(private), "--output", str(tmp_path / "out")],
                       cwd=tmp_path, env=clean_env(tmp_path, TMPDIR=str(tmp_path)), capture_output=True, text=True, timeout=120)
    log = r.stdout + r.stderr
    assert r.returncode == (1 if where else 0), log
    assert ("2 commit(s), 1 added or changed path(s)" in log) and (where is None or hit in log), log
    assert term not in log
