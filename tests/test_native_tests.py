"""tools/native_tests.py against a fixture tree and a fake `pio`: every planted fault must turn the run red, and a good tree green.

The script is copied into <fixture>/tools/ (it finds its projects from its own place), the fixture holds two tiny projects
with a platformio.ini each, and PIO names a fake pio that "builds" by writing a shell program.  No compiler, no PlatformIO.
"""
import os
import shutil
import stat
import subprocess
import sys

import pytest

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "native_tests.py")

FAKE_PIO = r'''#!/bin/sh
# fake: pio run -d DIR -e ENV.  The ini of DIR names, per env, a comment "; build: ok|fail" and "; run: ok|fail|none|<exit>".
d=$3; e=$5
b=$(sed -n "/^\[env:$e\]/,/^\[/p" "$d/platformio.ini" | sed -n 's/^; build: //p')
r=$(sed -n "/^\[env:$e\]/,/^\[/p" "$d/platformio.ini" | sed -n 's/^; run: //p')
[ "$b" = fail ] && { echo "error: planted build error"; exit 1; }
mkdir -p "$d/.pio/build/$e"
[ "$r" = none ] && exit 0
code=0; [ "$r" = fail ] && code=1
printf '#!/bin/sh\necho ran\nexit %s\n' "$code" > "$d/.pio/build/$e/program"
chmod +x "$d/.pio/build/$e/program"
'''


def ini(*envs):
    """envs: (name, platform, build, run)"""
    out = ["[env]\nextra_scripts = pre:x.py\n"]
    for name, plat, build, run in envs:
        out.append("[env:%s]\nplatform = %s\n; build: %s\n; run: %s\n" % (name, plat, build, run))
    return "\n".join(out)


GOOD_A = [("native_one", "native", "ok", "ok"), ("native_two", "native", "ok", "ok"), ("cyd_board", "espressif32", "ok", "ok")]
GOOD_B = [("native_three", "native", "ok", "ok")]


@pytest.fixture
def tree(tmp_path):
    def make(a=GOOD_A, b=GOOD_B, not_run=None):
        (tmp_path / "tools").mkdir(exist_ok=True)
        (tmp_path / "cyd").mkdir(exist_ok=True)
        (tmp_path / "firmware" / "reactive_core").mkdir(parents=True, exist_ok=True)
        (tmp_path / "cyd" / "platformio.ini").write_text(ini(*a))
        (tmp_path / "firmware" / "reactive_core" / "platformio.ini").write_text(ini(*b))
        src = open(SCRIPT).read()
        if not_run is not None:
            src = src.replace("NOT_RUN = {\n}", "NOT_RUN = {%s}" % not_run)
            assert "NOT_RUN = {%s}" % not_run in src
        # the real tables name real envs; the fixture has its own
        src = src.replace('\nif __name__', '\nRUN_ARGS.clear()\nDRIVERS.clear()\n\nif __name__')
        (tmp_path / "tools" / "native_tests.py").write_text(src)
        fake = tmp_path / "fakepio"
        fake.write_text(FAKE_PIO)
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        return tmp_path

    return make


def run(root, *args):
    env = dict(os.environ, PIO=str(root / "fakepio"))
    p = subprocess.run([sys.executable, str(root / "tools" / "native_tests.py"), *args], capture_output=True, text=True, env=env)
    return p.returncode, p.stdout + p.stderr


def test_green_tree_runs_every_native_env_and_only_those(tree):
    rc, out = run(tree())
    assert rc == 0, out
    for e in ("native_one", "native_two", "native_three"):
        assert e in out and "pass" in out
    assert "cyd_board" not in out


def test_planted_failing_check_is_red(tree):
    rc, out = run(tree(a=[("native_one", "native", "ok", "fail")]))
    assert rc == 1 and "RUN-FAIL(exit 1)" in out and "native_one" in out


def test_planted_build_error_is_red(tree):
    rc, out = run(tree(b=[("native_three", "native", "fail", "ok")]))
    assert rc == 1 and "BUILD-FAIL(exit 1)" in out and "planted build error" in out


def test_env_that_builds_no_program_is_red(tree):
    rc, out = run(tree(a=[("native_one", "native", "ok", "none")]))
    assert rc == 1 and "NO-PROGRAM" in out


def test_unknown_env_in_the_not_run_list_is_red(tree):
    rc, out = run(tree(not_run='"cyd/native_gone": "was removed"'))
    assert rc == 1 and "NOT_RUN names cyd/native_gone" in out


def test_not_run_entry_without_a_reason_is_red(tree):
    rc, out = run(tree(not_run='"cyd/native_one": " "'))
    assert rc == 1 and "has no reason" in out


def test_listed_env_is_built_but_not_run(tree):
    rc, out = run(tree(a=[("native_one", "native", "ok", "fail")], not_run='"cyd/native_one": "helper"'))
    assert rc == 0 and "built-not-run" in out


def test_new_env_in_an_ini_is_run_without_touching_the_script(tree):
    rc, out = run(tree(a=GOOD_A + [("native_brand_new", "native", "ok", "fail")]))
    assert rc == 1 and "native_brand_new" in out and "RUN-FAIL" in out


def test_native_name_on_another_platform_is_red(tree):
    rc, out = run(tree(a=GOOD_A + [("native_odd", "espressif32", "ok", "ok")]))
    assert rc == 1 and "BOOKKEEPING-FAIL" in out and "native_odd" in out


def test_native_platform_under_another_name_is_red(tree):
    rc, out = run(tree(a=GOOD_A + [("host_odd", "native", "ok", "ok")]))
    assert rc == 1 and "BOOKKEEPING-FAIL" in out and "host_odd" in out


def test_no_native_env_at_all_is_red(tree):
    rc, out = run(tree(a=[("cyd_board", "espressif32", "ok", "ok")], b=[]))
    assert rc == 1 and "no native env found" in out


def test_parts_cover_every_env_once(tree):
    root = tree(a=GOOD_A + [("native_four", "native", "ok", "ok")])
    seen = []
    for i in (1, 2, 3):
        rc, out = run(root, "--part", "%d/3" % i)
        assert rc == 0, out
        seen += [l.split()[0] for l in out.splitlines() if l.endswith(" pass")]
    assert sorted(seen) == ["native_four", "native_one", "native_three", "native_two"]


def test_part_that_holds_no_env_is_red_and_says_so(tree):
    # 3 native envs, part 4 of 4: the part is empty; a job that runs nothing must not be green
    rc, out = run(tree(), "--part", "4/4")
    assert rc == 1, out
    assert "no env in part 4/4" in out


def test_missing_ini_is_exit_2(tree):
    root = tree()
    os.remove(root / "cyd" / "platformio.ini")
    rc, out = run(root)
    assert rc == 2
