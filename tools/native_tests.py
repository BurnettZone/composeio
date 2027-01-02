#!/usr/bin/env python3
"""native_tests.py: build and run EVERY host ("native") PlatformIO env of the firmware, and fail if one is missing or red.

WHY.  A host test that no job runs rots unseen (a change to the repeat-write path broke native_nvs_unchanged on main and
nobody saw it).  This script makes "every native env runs" a property of the tree, not of somebody's memory:

  * the envs are READ from the two platformio.ini files below, never listed here;
  * an env is native when its platform is `native` (resolved through `extends`), and the name must start with `native`
    too, so that a rename or a wrong platform is an error and not a silent drop;
  * for each env: `pio run -d <project> -e <env>`, then `<project>/.pio/build/<env>/program`; exit 0 = pass, anything
    else (build error, non-zero exit, timeout, signal, a sanitizer report) = fail;
  * an env that is not run must be in NOT_RUN below WITH A REASON; an env in NOT_RUN that is not in the ini files any
    more is an error (so the list cannot rot); there is no third state: an env in
    the ini files is either run or listed, because the list of envs is the ini files and nothing else.
  * every run also appends to cyd/build_fingerprints.json (the build stamp, a pre: script of every env): not part of this
    script; a developer running it locally sees that file change.

Only envs whose platform is `native`: no chip toolchain is ever needed or downloaded.

  python3 tools/native_tests.py                     all envs, one line each
  python3 tools/native_tests.py --part 2/4          every 4th env (sorted), for parallel CI jobs; the union of parts 1..4 is all
  python3 tools/native_tests.py --list              the envs, and what would happen to each; builds nothing
  python3 tools/native_tests.py --log-dir DIR       keep each env's full build+run output in DIR/<env>.log
  PIO="python3 /path/pio1.py" python3 tools/native_tests.py   a different pio command line (default: pio)

Exit: 0 all green; 1 some env red or the bookkeeping wrong; 2 cannot run at all (no ini, no pio).
"""
import argparse
import configparser
import os
import re
import shlex
import shutil
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROJECTS = ["cyd", "firmware/reactive_core"]  # the two projects with native envs

# Envs that are BUILT but not RUN by this script, each with the reason.  Keep it short; every line is a gap in the net.
# "project/env" -> reason (native_test exists in both projects).  (Built means the compile and link still have to pass.)
NOT_RUN = {
}

RUN_TIMEOUT = int(os.environ.get("NATIVE_RUN_TIMEOUT", "600"))
BUILD_TIMEOUT = int(os.environ.get("NATIVE_BUILD_TIMEOUT", "900"))


def read_envs():
    """{(project, env): platform} for every env section, platform resolved through `extends`."""
    found = {}
    for proj in PROJECTS:
        ini = os.path.join(ROOT, proj, "platformio.ini")
        if not os.path.isfile(ini):
            print("native_tests: missing %s" % ini, file=sys.stderr)
            sys.exit(2)
        cp = configparser.RawConfigParser(strict=False, interpolation=None)
        cp.optionxform = str
        cp.read(ini, encoding="utf-8")

        def platform(sec, seen=()):
            if sec in seen or not cp.has_section(sec):
                return None
            if cp.has_option(sec, "platform"):
                return cp.get(sec, "platform").strip()
            for parent in re.split(r"[\s,]+", cp.get(sec, "extends", fallback="").strip()):
                for cand in ((parent, "env:" + parent) if parent else ()):
                    p = platform(cand, seen + (sec,))
                    if p:
                        return p
            return None

        for sec in cp.sections():
            if sec.startswith("env:"):
                found[(proj, sec[4:])] = platform(sec)
    return found


def native_envs():
    """sorted [(project, env)] of the native envs; exits 1 on a name/platform disagreement or a duplicate name."""
    bad = []
    native = []
    found = read_envs()
    for (proj, env), plat in sorted(found.items()):
        by_name = env.startswith("native")
        by_plat = plat == "native"
        if by_name != by_plat:
            bad.append("%s/%s: name %s native but platform is %r" % (proj, env, "is" if by_name else "is not", plat))
        if by_name or by_plat:
            native.append((proj, env))
    return native, bad


def check_book(native):
    """The bookkeeping errors: a not-run entry naming an env that does not exist, or without a reason."""
    keys = ["%s/%s" % x for x in native]
    errs = []
    for n in sorted(NOT_RUN):
        if n not in keys:
            errs.append("NOT_RUN names %s, which is not a native env in any platformio.ini (remove it)" % n)
        if not NOT_RUN[n].strip():
            errs.append("NOT_RUN entry %s has no reason" % n)
    for table, what in ((RUN_ARGS, "RUN_ARGS"), (DRIVERS, "DRIVERS")):
        for n in sorted(table):
            if n not in keys:
                errs.append("%s names %s, which is not a native env in any platformio.ini (remove it)" % (what, n))
    if not keys:
        errs.append("no native env found in %s" % ", ".join(PROJECTS))
    return errs


def tail(text, n=25):
    lines = text.rstrip().splitlines()
    return "\n".join(lines[-n:])


# What a program needs on its command line, where the ini's own usage comment says so ("project/env" -> argv after the program).
RUN_ARGS = {
    "cyd/native_null_unset": ["test/configs"],  # ini: `program test/configs`; without it the program prints usage and exits 2
}

# Envs whose program is a stdin FILTER, not a test: the test is the Python driver that feeds it (run from the repo root, the
# program's path last-but-cases).  "project/env" -> argv with {program}.  Fixed seed, so a red run can be repeated.
DRIVERS = {
    "cyd/native_bus_build_fuzz": ["python3", "python/scripts/bus_build_fuzz.py", "{program}", "3000", "1"],
    "cyd/native_bus_head_fuzz": ["python3", "python/scripts/bus_head_fuzz.py", "{program}", "3000", "1"],
}


def do_env(pio, proj, env, log_dir):
    """returns (ok, word, seconds, output_tail)"""
    key = proj + "/" + env
    tag = proj.replace("/", "-") + "-" + env
    pdir = os.path.join(ROOT, proj)
    t0 = time.monotonic()
    out = ""
    try:
        b = subprocess.run(pio + ["run", "-d", pdir, "-e", env], capture_output=True, text=True, errors="replace",
                           timeout=BUILD_TIMEOUT, stdin=subprocess.DEVNULL)
        out += b.stdout + b.stderr
        if b.returncode != 0:
            return finish(False, "BUILD-FAIL(exit %d)" % b.returncode, t0, out, log_dir, tag)
    except subprocess.TimeoutExpired:
        return finish(False, "BUILD-TIMEOUT", t0, out, log_dir, tag)
    if key in NOT_RUN:
        return finish(True, "built-not-run", t0, out, log_dir, tag)
    prog = os.path.join(pdir, ".pio", "build", env, "program")
    if not os.path.isfile(prog):
        return finish(False, "NO-PROGRAM", t0, out + "\nnot found: %s\n" % prog, log_dir, tag)
    if key in DRIVERS:
        cmd, cwd = [x.replace("{program}", prog) for x in DRIVERS[key]], ROOT
    else:
        cmd, cwd = [prog] + RUN_ARGS.get(key, []), pdir
    # the repo's own composebus and composeio, never a copy installed on the machine
    envv = dict(os.environ, PYTHONPATH=os.pathsep.join([os.path.join(ROOT, "python", "composebus"), os.path.join(ROOT, "python")]))
    try:
        r = subprocess.run(cmd, cwd=cwd, env=envv, capture_output=True, text=True, errors="replace",
                           timeout=RUN_TIMEOUT, stdin=subprocess.DEVNULL)
        out += "\n--- run: %s ---\n" % " ".join(cmd) + r.stdout + r.stderr
        if r.returncode != 0:
            return finish(False, "RUN-FAIL(exit %d)" % r.returncode, t0, out, log_dir, tag)
    except subprocess.TimeoutExpired:
        return finish(False, "RUN-TIMEOUT", t0, out, log_dir, tag)
    return finish(True, "pass", t0, out, log_dir, tag)


def finish(ok, word, t0, out, log_dir, tag):
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)
        with open(os.path.join(log_dir, tag + ".log"), "w", encoding="utf-8") as f:
            f.write(out)
    return ok, word, time.monotonic() - t0, tail(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--part", help="i/n: run every n-th env of the sorted list, starting at the i-th (1-based)")
    ap.add_argument("--list", action="store_true", help="list the envs and their treatment; build nothing")
    ap.add_argument("--log-dir", help="write <env>.log here")
    a = ap.parse_args()
    pio = shlex.split(os.environ.get("PIO", "pio"))
    if not a.list and not shutil.which(pio[0]):
        print("native_tests: cannot run %r (not found)" % pio[0], file=sys.stderr)
        return 2

    native, bad = native_envs()
    errs = bad + check_book(native)
    part = (1, 1)
    if a.part:
        m = re.fullmatch(r"(\d+)/(\d+)", a.part)
        if not m or not (1 <= int(m.group(1)) <= int(m.group(2))):
            print("native_tests: --part wants i/n with 1 <= i <= n", file=sys.stderr)
            return 2
        part = (int(m.group(1)), int(m.group(2)))
    mine = [x for k, x in enumerate(native) if k % part[1] == part[0] - 1]
    print("native_tests: %d native envs, %d in this part (%d/%d), %d not run (built only)" %
          (len(native), len(mine), part[0], part[1], len(NOT_RUN)))
    for e in errs:
        print("BOOKKEEPING-FAIL  " + e)
    failed = len(errs)
    if a.list:
        for proj, env in mine:
            print("%-34s %-24s %s" % (env, proj, "built only: " + NOT_RUN[proj + "/" + env] if proj + "/" + env in NOT_RUN else "build+run"))
        return 1 if failed else 0
    if failed and not native:
        return 1
    if not mine:
        print("BOOKKEEPING-FAIL  no env in part %d/%d: the part would run nothing and pass" % part)
        return 1
    for proj, env in mine:
        ok, word, secs, shown = do_env(pio, proj, env, a.log_dir)
        print("%-34s %-22s %6.1fs  %s" % (env, proj, secs, word), flush=True)
        if not ok:
            failed += 1
            print("    " + shown.replace("\n", "\n    "), flush=True)
    print("native_tests: %d red of %d in this part" % (failed, len(mine)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
