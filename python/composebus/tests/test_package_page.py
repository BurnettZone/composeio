"""The package's page on PyPI is its README: each program in it runs as it stands there and prints what it says."""
from __future__ import annotations

import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

import composebus

TOP = Path(__file__).resolve().parents[1]
README = (TOP / "README.md").read_text(encoding="utf-8")
CHANGELOG = (TOP / "CHANGELOG.md").read_text(encoding="utf-8")
PROGRAMS = {re.match(r"# (\w+\.py)\n", text).group(1): text
            for text in re.findall(r"^```python\n(.*?)^```$", README, re.M | re.S)}
PRINTED = re.findall(r"^```text\n(.*?)^```$", README, re.M | re.S)
REPOSITORY = "https://github.com/BurnettZone/composeio"


@pytest.fixture
def started(tmp_path):
    """Writes the README's programs to files as they stand, and starts one; at the end none is left running."""
    for name, text in PROGRAMS.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONPATH": str(Path(composebus.__file__).resolve().parents[1])}
    running = []

    def start(name, *args):
        one = subprocess.Popen([sys.executable, name, *args], cwd=tmp_path, env=env, text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        running.append(one)
        return one
    yield start
    for one in running:
        one.kill()
        one.communicate()


def ended(program) -> tuple:
    """-> what the program printed, its errors and its exit code, once it has ended."""
    out, err = program.communicate(timeout=60)
    return out, err, program.returncode


def listens(port: int) -> bool:
    """True once a program on this computer takes connections at the port; False after 30 s without one."""
    for _ in range(300):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=5).close()
            return True
        except ConnectionRefusedError:
            time.sleep(0.1)
    return False


def test_the_readme_holds_the_programs_that_are_tested_here():
    assert list(PROGRAMS) == ["start.py", "measure.py", "hub.py", "edge.py"] and len(PRINTED) == 4
    assert README.count("```") == 2 * (len(PROGRAMS) + len(PRINTED))


@pytest.mark.parametrize("name, printed", [("start.py", 0), ("measure.py", 1)])
def test_a_program_prints_what_the_readme_says(started, name, printed):
    assert ended(started(name)) == (PRINTED[printed], "", 0)


def test_the_two_linked_programs_print_what_the_readme_says(started):
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    hub = started("hub.py", str(port))
    assert listens(port)
    edge = started("edge.py", str(port))
    lines = {"hub": "".join(hub.stdout.readline() for _ in PRINTED[2].splitlines()),
             "edge": "".join(edge.stdout.readline() for _ in PRINTED[3].splitlines())}
    assert lines == {"hub": PRINTED[2], "edge": PRINTED[3]}
    time.sleep(0.5)                         # both wait in park() by now
    for program in (edge, hub):
        program.send_signal(signal.SIGINT)  # Ctrl-C
        assert ended(program) == ("", "", 0)


def test_a_stranger_can_follow_every_link():
    """Each points into this repository's main, to a file that this tree has; and no path or spec number stands alone."""
    root = TOP.parents[1]
    links = re.findall(r"\]\((.*?)\)", README)
    assert links and all(link.startswith(REPOSITORY) for link in links)
    for path in re.findall(rf"{REPOSITORY}/(?:blob|tree)/main/([^)]*)", README):
        assert (root / path).exists(), path
    assert not re.search(r"\[[A-Z]+[:-]|\bspec \d|§|python/composebus", re.sub(r"\(https.*?\)", "", README))


def test_the_page_names_the_source_and_the_changelog():
    project = (TOP / "pyproject.toml").read_text(encoding="utf-8")
    urls = dict(re.findall(r'^(\w+) = "(https://.*)"$', project, re.M))
    assert urls == {"Source": f"{REPOSITORY}/tree/main/python/composebus",
                    "Changelog": f"{REPOSITORY}/blob/main/python/composebus/CHANGELOG.md"}
    assert urls["Changelog"] in README and "What can break you" in README and "What can break you" in CHANGELOG
    assert re.search(r"^## (\S+) ", CHANGELOG, re.M).group(1) == composebus.__version__


def test_the_source_archive_holds_the_changelog_and_no_tests(tmp_path):
    pytest.importorskip("setuptools")
    build = "import sys; from setuptools import build_meta; build_meta.build_sdist(sys.argv[1])"
    source = tmp_path / "source"
    shutil.copytree(TOP, source, ignore=shutil.ignore_patterns("*.egg-info", "build", "__pycache__"))
    done = subprocess.run([sys.executable, "-c", build, str(tmp_path)], cwd=source, capture_output=True, text=True,
                          timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    [archive] = tmp_path.glob("*.tar.gz")
    with tarfile.open(archive) as held:
        names = {name.partition("/")[2] for name in held.getnames()}
    assert {"CHANGELOG.md", "README.md", "LICENSE", "PKG-INFO", "composebus/peer/hub.py"} <= names
    assert not [name for name in names if name.startswith("tests")]
