"""The commit gate tests the tree it is committing (scripts/pre-commit-tests.sh).

Every test runs the REAL script, copied into a small fixture tree that holds only what the
script needs, with the interpreter replaced by a stub that records what the gate hands it:
which interpreter, the working directory, PYTHONPATH, which GIT_* variables, and which
`composebus` a child would import. Nothing is installed and no suite runs.

What is held here:
  * a stale `composebus` earlier-installed in site-packages cannot beat the tree's own;
  * a tree that cannot import its own `composebus` and `composeio` is REFUSED (exit 2);
  * the interpreter is `$PYTHON`, else `<tree>/.venv/bin/python`, else `python3`, and the
    gate says which, with its origin;
  * the test children see no GIT_* variable that a `git commit -a`, `git commit <path>` or
    `git -c ... commit` exported into the hook, while the change set is still computed from
    the exported (temporary) index;
  * each arm's PYTHONPATH: the tree's entries first, the caller's after, and the
    compose_plugins arm exactly the two entries CI uses;
  * every arm's test child sees PYTHONDONTWRITEBYTECODE=1, as CI sets it.

To prove a test can fail, run the file against an earlier script:
    PRECOMMIT_TREE_PIN_SCRIPT=<path to the earlier script> pytest tests/test_precommit_tree_pin.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_SCRIPT = Path(os.environ.get("PRECOMMIT_TREE_PIN_SCRIPT") or _REPO / "scripts" / "pre-commit-tests.sh")
_TIMEOUT = 120

# The stub standing in for the interpreter. Anything but `-m pytest` and the gate's own
# `.lts` arm goes to the real interpreter, so the gate's preflight really imports.
_STUB = """#!/bin/sh
case "$*" in *lts_property_gate.py*) exit 0;; esac
if [ "$1" = "-m" ] && [ "$2" = "pytest" ]; then
  {
    echo "INTERP __LABEL__"
    echo "ARGS $*"
    echo "CWD $(pwd -P)"
    echo "PYTHONPATH ${PYTHONPATH-<unset>}"
    echo "NOBYTECODE ${PYTHONDONTWRITEBYTECODE-<unset>}"
    env | sed -n 's/^\\(GIT_[A-Za-z0-9_]*\\)=.*/GITVAR \\1/p'
    printf 'BUS '
    "$REAL_PYTHON" -c 'import composebus; print(composebus.__file__)'
    echo END
  } >> "$PROBE_LOG"
  exit 0
fi
exec "$REAL_PYTHON" "$@"
"""


def _write_stub(path: Path, label: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_STUB.replace("__LABEL__", label))
    path.chmod(0o755)
    return path


def _env(tmp: Path, **extra: str) -> dict:
    """A clean child environment: nothing of the caller's git or python variables."""
    home = tmp / "home"
    home.mkdir(exist_ok=True)
    gitcfg = tmp / "gitconfig"
    gitcfg.write_text("[user]\n\tname = t\n\temail = t@test.invalid\n")
    env = {
        "PATH": os.pathsep.join([str(Path(shutil.which("git")).parent), "/usr/bin", "/bin"]),
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": str(gitcfg),
        "GIT_CONFIG_NOSYSTEM": "1",
        "LC_ALL": "C",
        "REAL_PYTHON": sys.executable,
        "PROBE_LOG": str(tmp / "probe.log"),
        "SDL_VIDEODRIVER": "dummy",
    }
    assert Path(env["HOME"]).is_relative_to(tmp) and Path(env["GIT_CONFIG_GLOBAL"]).is_relative_to(tmp)
    env.update(extra)
    return env


def _git(tree: Path, env: dict, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(tree), "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
        capture_output=True, text=True, env=env, timeout=_TIMEOUT)
    assert done.returncode == 0, f"git {args}: {done.stderr}"
    return done.stdout


def _tree(tmp: Path, env: dict, *, bus_package: bool = True) -> Path:
    """A fixture repository holding the script under test and stand-ins for the packages."""
    tree = tmp / "tree"
    (tree / "scripts").mkdir(parents=True)
    shutil.copy(_SCRIPT, tree / "scripts" / "pre-commit-tests.sh")
    (tree / "scripts" / "pre-commit-tests.sh").chmod(0o755)
    (tree / "scripts" / "lts_property_gate.py").write_text("")
    (tree / "python" / "composeio").mkdir(parents=True)
    (tree / "python" / "composeio" / "__init__.py").write_text("")
    if bus_package:
        (tree / "python" / "composebus" / "composebus").mkdir(parents=True)
        (tree / "python" / "composebus" / "composebus" / "__init__.py").write_text('__version__ = "0.1.6"\n')
    else:
        (tree / "python" / "composebus").mkdir(parents=True)
    (tree / "README").write_text("base\n")
    _git(tree, env, "init", "-q", "-b", "main")
    _git(tree, env, "add", "-A")
    _git(tree, env, "commit", "-qm", "base")
    return tree


# One file per arm, so a single range selects every arm that runs python.
_ARM_FILES = {
    "python/tests/t.py": "python arm",
    "compose_projects/intelligence/x.py": "intelligence arm",
    "tests/t.py": "top-level arm",
    "scripts/branch_hygiene.py": "scripts arm",
    "python/composebus/tests/t.py": "composebus arm",
    "python/compose_plugins/tests/t.py": "compose_plugins arm",
}


def _land(tree: Path, env: dict, files=_ARM_FILES) -> str:
    base = _git(tree, env, "rev-parse", "HEAD").strip()
    for rel in files:
        p = tree / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x = 1\n")
    _git(tree, env, "add", "-A")
    _git(tree, env, "commit", "-qm", "change")
    return f"{base}..{_git(tree, env, 'rev-parse', 'HEAD').strip()}"


def _run(tree: Path, env: dict, *args: str):
    return subprocess.run(["bash", str(tree / "scripts" / "pre-commit-tests.sh"), *args],
                          capture_output=True, text=True, env=env, timeout=_TIMEOUT, cwd=str(tree))


def _records(tmp: Path) -> list:
    """The probe log as a list of dicts, one per pytest invocation the gate made."""
    log = tmp / "probe.log"
    if not log.exists():
        return []
    out, cur = [], None
    for line in log.read_text().splitlines():
        key, _, val = line.partition(" ")
        if key == "INTERP":
            cur = {"interp": val, "gitvars": []}
        elif key == "END":
            out.append(cur)
        elif key == "GITVAR":
            cur["gitvars"].append(val)
        else:
            cur[key.lower()] = val
    return out


def _by_arm(records: list, tree: Path) -> dict:
    """The record of each arm, keyed "<working directory relative to the tree>:<pytest target>"."""
    root = tree.resolve()
    return {f"{Path(r['cwd']).relative_to(root)}:{r['args'].split()[2]}": r for r in records}


@pytest.fixture()
def rig(tmp_path):
    env = _env(tmp_path)
    stub = _write_stub(tmp_path / "bin" / "py", "pinned-stub")
    return tmp_path, env, stub


# --------------------------------------------------------------------------------------
# A stale installed composebus cannot beat the tree's.
# --------------------------------------------------------------------------------------
def _stale_site(tmp: Path) -> str:
    """Reproduce a stale install without installing anything: a REGULAR `composebus` package
    where site-packages sits on sys.path (at its place, or at the end if there is none). A
    regular package anywhere on the path beats a namespace folder such as python/composebus,
    which is the defect. Its place is BEFORE the interpreter's own site-packages entries, so
    an editable install of some other tree in the interpreter cannot stand in for it."""
    (tmp / "fake-site" / "composebus").mkdir(parents=True)
    (tmp / "fake-site" / "composebus" / "__init__.py").write_text('__version__ = "0.1.5"\n')
    (tmp / "env").mkdir()
    (tmp / "env" / "sitecustomize.py").write_text(
        "import sys\n"
        "at = [i for i, p in enumerate(sys.path) if p.endswith('site-packages')]\n"
        f"sys.path.insert(at[0] if at else len(sys.path), {str(tmp / 'fake-site')!r})\n")
    return str(tmp / "env")


def test_a_stale_installed_composebus_loses_to_the_trees_own(rig):
    tmp, env, stub = rig
    env.update(PYTHON=str(stub), PYTHONPATH=_stale_site(tmp))
    tree = _tree(tmp, env)
    # The fixture itself must show the defect, or the test proves nothing.
    bare = subprocess.run([sys.executable, "-c", "import composebus; print(composebus.__file__)"],
                          capture_output=True, text=True, env=env, cwd=str(tree / "python"), timeout=_TIMEOUT)
    assert "fake-site" in bare.stdout, f"the stale install is not winning in the fixture: {bare.stdout}{bare.stderr}"
    done = _run(tree, env, "--range", _land(tree, env))
    assert done.returncode == 0, done.stdout + done.stderr
    recs = _records(tmp)
    assert len(recs) >= 6, f"expected one record per arm, got {len(recs)}:\n{done.stdout}"
    root = str(tree.resolve())
    for r in recs:
        if "-o pythonpath=." in r["args"]:
            continue  # the composebus arm: pytest itself puts python/composebus on sys.path
        assert r["bus"].startswith(root), f"{r['args']}: composebus came from {r['bus']}, not under the tree {root}"


# --------------------------------------------------------------------------------------
# The preflight refuses a tree that cannot import its own packages.
# --------------------------------------------------------------------------------------
def test_preflight_refuses_a_tree_without_its_composebus_package(rig):
    tmp, env, stub = rig
    env.update(PYTHON=str(stub))
    tree = _tree(tmp, env, bus_package=False)
    done = _run(tree, env, "--range", _land(tree, env, {"python/tests/t.py": ""}))
    assert done.returncode == 2, f"exit {done.returncode}, expected 2 (could not determine):\n{done.stdout}{done.stderr}"
    assert "composebus" in done.stderr, done.stderr
    assert _records(tmp) == [], "a suite ran although the preflight refused"


def test_preflight_passes_a_tree_with_both_packages(rig):
    tmp, env, stub = rig
    env.update(PYTHON=str(stub))
    tree = _tree(tmp, env)
    done = _run(tree, env, "--range", _land(tree, env, {"python/tests/t.py": ""}))
    assert done.returncode == 0, done.stdout + done.stderr
    assert len(_records(tmp)) == 1
    assert "composebus=" in done.stdout and "composeio=" in done.stdout, done.stdout


def test_preflight_is_not_run_by_a_dry_run(rig):
    tmp, env, stub = rig
    env.update(PYTHON=str(stub))
    tree = _tree(tmp, env, bus_package=False)
    done = _run(tree, env, "--range", _land(tree, env, {"python/tests/t.py": ""}), "--dry-run")
    assert done.returncode == 0, done.stdout + done.stderr


def test_print_python_runs_the_preflight_and_names_what_it_found(rig):
    tmp, env, stub = rig
    env.update(PYTHON=str(stub))
    good = _tree(tmp, env)
    done = _run(good, env, "--print-python")
    assert done.returncode == 0, done.stdout + done.stderr
    py = done.stdout
    assert str(stub) in py and "$PYTHON" in py, py
    assert str(good / "python" / "composebus") in py, py
    assert str(good.resolve() / "python" / "composebus" / "composebus" / "__init__.py") in py, py


def test_print_python_refuses_a_foreign_composebus(rig):
    tmp, env, stub = rig
    env.update(PYTHON=str(stub))
    tree = _tree(tmp, env, bus_package=False)
    env["PYTHONPATH"] = _stale_site(tmp)
    done = _run(tree, env, "--print-python")
    assert done.returncode == 2, done.stdout + done.stderr
    assert "fake-site" in done.stderr and "NOT under" in done.stderr, done.stderr


# --------------------------------------------------------------------------------------
# Interpreter order: $PYTHON, then <tree>/.venv/bin/python, then python3.
# --------------------------------------------------------------------------------------
def _interpreter_rig(tmp: Path, env: dict, *, python_var: bool, venv: bool):
    env["PATH"] = str(tmp / "pathbin") + os.pathsep + env["PATH"]
    _write_stub(tmp / "pathbin" / "python3", "python3-on-path")
    other = _write_stub(tmp / "other" / "py", "python-variable")
    if python_var:
        env["PYTHON"] = str(other)
    tree = _tree(tmp, env)
    if venv:
        _write_stub(tree / ".venv" / "bin" / "python", "tree-venv")
    return tree


@pytest.mark.parametrize("python_var, venv, label, origin", [
    (True, True, "python-variable", "$PYTHON"),
    (False, True, "tree-venv", ".venv"),
    (False, False, "python3-on-path", "python3 on PATH"),
])
def test_interpreter_order(tmp_path, python_var, venv, label, origin):
    env = _env(tmp_path)
    tree = _interpreter_rig(tmp_path, env, python_var=python_var, venv=venv)
    done = _run(tree, env, "--range", _land(tree, env, {"python/tests/t.py": ""}))
    assert done.returncode == 0, done.stdout + done.stderr
    assert [r["interp"] for r in _records(tmp_path)] == [label], "the wrong interpreter ran the suite"
    said = [ln for ln in done.stdout.splitlines() if "interpreter" in ln]
    assert said and origin in said[0], f"the opening output does not name the origin {origin!r}:\n{done.stdout}"
    pp = _run(tree, env, "--print-python")
    assert origin in pp.stdout, pp.stdout


# --------------------------------------------------------------------------------------
# Git variables do not reach the test children; the change set still follows them.
# --------------------------------------------------------------------------------------
# The caller's isolation of git's global and system configuration is not a repository pointer;
# the gate leaves it alone, and so these two are expected to reach the children.
_KEPT = ["GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM"]


def _git_leak(tmp: Path) -> dict:
    return {
        "GIT_INDEX_FILE": str(tmp / "some-index"),
        "GIT_CONFIG_PARAMETERS": "'core.abbrev'='7'",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.abbrev",
        "GIT_CONFIG_VALUE_0": "7",
    }


def test_git_variables_do_not_reach_the_test_children(rig):
    tmp, env, stub = rig
    env.update(PYTHON=str(stub))
    tree = _tree(tmp, env)
    rng = _land(tree, env)
    env.update(_git_leak(tmp))
    done = _run(tree, env, "--range", rng)
    assert done.returncode == 0, done.stdout + done.stderr
    recs = _records(tmp)
    assert len(recs) >= 6
    for r in recs:
        assert sorted(r["gitvars"]) == _KEPT, f"{r['args']}: the child sees {r['gitvars']}"


def test_git_variables_do_not_reach_a_staged_gate_either(rig):
    """The hook's own mode: the staged set is read through the exported temporary index, and
    the children still see no git variable."""
    tmp, env, stub = rig
    env.update(PYTHON=str(stub))
    tree = _tree(tmp, env)
    shutil.copy(tree / ".git" / "index", tmp / "index-before")
    (tree / "python" / "tests").mkdir(parents=True)
    (tree / "python" / "tests" / "t.py").write_text("x = 1\n")
    _git(tree, env, "add", "python/tests/t.py")
    env.update(_git_leak(tmp))
    env["GIT_INDEX_FILE"] = str(tree / ".git" / "index")
    done = _run(tree, env)
    assert done.returncode == 0, done.stdout + done.stderr
    recs = _records(tmp)
    assert len(recs) == 1 and sorted(recs[0]["gitvars"]) == _KEPT, recs


def test_the_change_set_still_follows_an_exported_index(rig):
    tmp, env, stub = rig
    env.update(PYTHON=str(stub))
    tree = _tree(tmp, env)
    shutil.copy(tree / ".git" / "index", tmp / "index-before")
    (tree / "python" / "tests").mkdir(parents=True)
    (tree / "python" / "tests" / "t.py").write_text("x = 1\n")
    _git(tree, env, "add", "python/tests/t.py")
    plain = _run(tree, env, "--cached", "--dry-run")
    assert "python/tests suite(s)" in plain.stdout, plain.stdout
    env["GIT_INDEX_FILE"] = str(tmp / "index-before")
    followed = _run(tree, env, "--cached", "--dry-run")
    assert "nothing staged -> pass" in followed.stdout, followed.stdout


# --------------------------------------------------------------------------------------
# Each arm's PYTHONPATH.
# --------------------------------------------------------------------------------------
def test_each_arm_gets_its_own_path(rig):
    tmp, env, stub = rig
    env.update(PYTHON=str(stub), PYTHONPATH="/caller/one:/caller/two")
    tree = _tree(tmp, env)
    done = _run(tree, env, "--range", _land(tree, env))
    assert done.returncode == 0, done.stdout + done.stderr
    py = str(tree / "python")
    got = _by_arm(_records(tmp), tree)
    caller = "/caller/one:/caller/two"
    # Python arm: the tree's composebus first, composeio from the working directory.
    assert got["python:tests"]["pythonpath"] == f"{py}/composebus:{caller}"
    # Arms run from the repository root: both folders, then the caller's.
    for arm in (".:compose_projects/intelligence", ".:tests", ".:scripts/tests"):
        assert got[arm]["pythonpath"] == f"{py}/composebus:{py}:{caller}", arm
    # compose_plugins: CI's two entries and nothing of the caller's.
    assert got["python:compose_plugins/tests"]["pythonpath"] == f"{py}/compose_plugins:{py}/composebus"
    # composebus keeps its `-o pythonpath=.` and the caller's own path.
    assert "-o pythonpath=." in got["python:composebus/tests"]["args"]
    assert got["python:composebus/tests"]["pythonpath"] == caller


def test_a_caller_with_no_path_gets_only_the_trees(rig):
    tmp, env, stub = rig
    env.update(PYTHON=str(stub))
    tree = _tree(tmp, env)
    done = _run(tree, env, "--range", _land(tree, env))
    assert done.returncode == 0, done.stdout + done.stderr
    got = _by_arm(_records(tmp), tree)
    py = str(tree / "python")
    assert got["python:tests"]["pythonpath"] == f"{py}/composebus"
    assert got[".:scripts/tests"]["pythonpath"] == f"{py}/composebus:{py}"
    assert got["python:composebus/tests"]["pythonpath"] == "<unset>"


def test_the_register_of_listeners_gets_the_root_arms_path(rig):
    """The register of listeners runs from the repository root when a Python file changes and
    tests/ as a whole does not run. It follows the python arm, so without its own pin it would
    inherit that arm's path (no `python/`) instead of the root arms' path."""
    tmp, env, stub = rig
    env.update(PYTHON=str(stub), PYTHONPATH="/caller/one:/caller/two")
    tree = _tree(tmp, env)
    (tree / "tests").mkdir()
    (tree / "tests" / "test_listen_register.py").write_text("")
    _git(tree, env, "add", "-A")
    _git(tree, env, "commit", "-qm", "the register is in the tree")
    rng = _land(tree, env, {"python/tests/t.py": "python arm"})
    env.update(_git_leak(tmp))
    done = _run(tree, env, "--range", rng)
    assert done.returncode == 0, done.stdout + done.stderr
    got = _by_arm(_records(tmp), tree)
    py = str(tree / "python")
    arm = ".:tests/test_listen_register.py"
    assert arm in got, f"the register of listeners did not run: {sorted(got)}:\n{done.stdout}"
    assert got[arm]["pythonpath"] == f"{py}/composebus:{py}:/caller/one:/caller/two"
    assert got[arm]["bus"].startswith(str(tree.resolve())), got[arm]["bus"]
    assert sorted(got[arm]["gitvars"]) == _KEPT, got[arm]["gitvars"]
    assert got[arm]["nobytecode"] == "1", got[arm]


# --------------------------------------------------------------------------------------
# No test child writes bytecode.
# --------------------------------------------------------------------------------------
def test_no_test_child_writes_bytecode(rig):
    """Some tests compare the bytes of a folder a child imported from: a __pycache__ written
    there turns them red here although they pass in CI."""
    tmp, env, stub = rig
    env.update(PYTHON=str(stub))
    assert "PYTHONDONTWRITEBYTECODE" not in env, "the caller must not be what sets it"
    tree = _tree(tmp, env)
    done = _run(tree, env, "--range", _land(tree, env))
    assert done.returncode == 0, done.stdout + done.stderr
    got = _by_arm(_records(tmp), tree)
    assert len(got) >= 6, f"expected one record per arm, got {sorted(got)}:\n{done.stdout}"
    assert {arm: r["nobytecode"] for arm, r in got.items()} == dict.fromkeys(got, "1")
