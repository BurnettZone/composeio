"""Nothing in this repository opens a port that nobody has looked at.

A scan for the known ways to open a socket always misses one. So this test looks for WORDS (bind, listen, serve,
anything that ends in Server, uvicorn, 0.0.0.0 and the like) in the names and the texts of every Python file outside the
test folders, and in the lines of the container files that publish a port or set a host. Each file that holds one stands in
tests/listen_register.json with its words, how often each occurs, and one line that says what they are. A new file, or a
new word in a registered file, fails here until a person has looked and has written the line.

A registered file that opens a port for other programs ("listens": true) must call the shared decision, `listen_host`, and
`warn_if_open`. That is read from the syntax tree, so a comment does not count. A copy of the decision must be the text of
python/composeio/listen_policy.py, word for word.

Standard library and pytest only, and no service is started: test_listen_on_this_machine.py starts them.
What this does not see: a port opened by a program that is not Python, or by text that the program builds as it runs.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import logging
import os
import re
import subprocess
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CANONICAL = ROOT / "python" / "composeio" / "listen_policy.py"
REGISTER = ROOT / "tests" / "listen_register.json"
TEST_FOLDERS = {"tests", "test"}
DECISION = {"listen_host", "warn_if_open"}

WORDS = re.compile(
    r"\b_*(?:bind|listen|serve)\b|serve_forever|listen(?:TCP|UDP|UNIX|SSL)"
    r"|(?:create|start|open|make|run|bind)_\w*(?:server|listener|endpoint|sockets)|run_(?:app|simple|wsgi)|\bapp\.run\b"
    r"|\w*(?:Server|Listener|TCPSite|SockSite|UnixSite|BaseManager|SyncManager|FastMCP)\b|\w+\.server\b|socketserver|wsgiref|SOCK_DGRAM"
    r"|uvicorn|hypercorn|gunicorn|daphne|waitress|granian|werkzeug|[Ff]lask|bottle|cherrypy|sanic|tornado|twisted"
    r"|\bgrpc|\bzmq|aiohttp|websockets|\b0\.0\.0\.0\b|\bnc(?:at)? -\w*l|socat")
CONTAINER_FILE = re.compile(r"(?i)(docker|container)file|\.ya?ml$")
CONTAINER_LINE = re.compile(
    r"(?i)^\s*(-\s*)?(expose|ports|published|host_ip|network_mode)\s*:|^\s*expose\s|^\s*env\s+\w*host|host\w*\s*=|--host|--publish|0\.0\.0\.0"
    r"""|^\s*-\s*["']?([\w.:\[\]${}-]+:)?\d+(-\d+)?:\d+""")


# ---- what the files hold ---------------------------------------------------------------------------------------------------

def _files(root: Path) -> list[str]:
    """Every file of the checkout, new ones too, without what git ignores; every file of a folder that is no checkout."""
    if not (root / ".git").exists():
        return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}  # a commit hook sets these for another command
    out = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                         env=env, capture_output=True, text=True, check=True).stdout
    return sorted({f for f in out.split("\0") if f and (root / f).is_file()})


def _docstrings(tree: ast.AST) -> set[int]:
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    return {id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, owners) and n.body and isinstance(n.body[0], ast.Expr)}


def _texts(tree: ast.AST):
    """Every name, imported module and text of the program. Comments and docstrings open nothing."""
    docstrings = _docstrings(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            yield node.id
        elif isinstance(node, ast.Attribute):
            yield "app.run" if node.attr == "run" and getattr(node.value, "id", "") == "app" else node.attr
        elif isinstance(node, ast.alias):
            yield node.name
        elif isinstance(node, ast.ImportFrom):
            yield node.module or ""
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            yield node.value


def python_hits(source: str) -> Counter:
    return Counter(m.group(0) for text in _texts(ast.parse(source)) for m in WORDS.finditer(text))


def container_hits(source: str) -> Counter:
    """The whole line is the word here, so that a changed address is a new one."""
    return Counter(ln.strip() for ln in source.splitlines()
                   if CONTAINER_LINE.search(ln) and not ln.lstrip().startswith("#"))


def found(root: Path) -> dict[str, dict[str, int]]:
    """File -> its words and how often each occurs, for every file outside the test folders that holds one."""
    out = {}
    for rel in _files(root):
        path = root / rel
        if TEST_FOLDERS & set(rel.split("/")[:-1]):
            continue
        if path.suffix in (".py", ".pyw"):
            hits = python_hits(path.read_text(encoding="utf-8"))
        elif CONTAINER_FILE.search(path.name) and path.suffix != ".md":
            hits = container_hits(path.read_text(encoding="utf-8"))
        else:
            continue
        if hits:
            out[rel] = dict(hits)
    return out


# ---- the judgement -----------------------------------------------------------------------------------------------------------

def _called(tree: ast.AST) -> set[str]:
    return {getattr(n.func, "attr", getattr(n.func, "id", "")) for n in ast.walk(tree) if isinstance(n, ast.Call)}


def _made(tree: ast.AST) -> list[str]:
    """The names of the shared decision that this file makes itself: a function, an assignment or an `as`."""
    names = [getattr(n, "name", "") for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    names += [n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)]
    names += [n.asname for n in ast.walk(tree) if isinstance(n, ast.alias) and n.asname]
    return sorted(n for n in names if n in DECISION)


def register_faults(root: Path, register: dict) -> list[str]:
    """What differs between the files of `root` and the register."""
    now, out = found(root), []
    for rel in sorted(now.keys() | register.keys()):
        want = register.get(rel, {}).get("hits")
        if now.get(rel) != want:
            out.append(f"{rel}: look at it, then put what it holds into tests/listen_register.json: {json.dumps(now.get(rel))}, not {want}")
        elif len(register[rel]["what"].split()) < 3:
            out.append(f"{rel}: say in a line what it is")
    return out


def decision_faults(root: Path, register: dict, canonical: str) -> list[str]:
    """A listener that does not call the shared decision, and a decision that is not the shared one."""
    out = []
    for rel in (f for f in _files(root) if f.endswith((".py", ".pyw")) and not TEST_FOLDERS & set(f.split("/")[:-1])):
        text = (root / rel).read_text(encoding="utf-8")
        tree = ast.parse(text)
        missing = DECISION - _called(tree) if register.get(rel, {}).get("listens") else set()
        if missing:
            out.append(f"{rel} opens a port and never calls {sorted(missing)}")
        made = _made(tree)
        if made and (made != sorted(DECISION) or canonical not in text):
            out.append(f"{rel} makes {made} itself, not with the text of {CANONICAL.name} (scripts/sync_listen_policy.py writes the copies)")
    return out


def test_every_file_that_could_open_a_port_is_in_the_register():
    assert register_faults(ROOT, json.loads(REGISTER.read_text())) == []


def test_every_listener_calls_the_shared_decision_and_every_copy_of_it_is_the_same_text():
    register = json.loads(REGISTER.read_text())
    assert decision_faults(ROOT, register, CANONICAL.read_text()) == []
    assert sum(entry.get("listens", False) for entry in register.values()) >= 10, "the register names the listeners"


# ---- the test can fail ---------------------------------------------------------------------------------------------------------

LISTENER = ("from http.server import HTTPServer\nfrom listen_policy import listen_host, warn_if_open\n"
            "server = HTTPServer((listen_host(None), 0), None)\nwarn_if_open('x', 'y', 1)\n")


def _planted(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)


def _look(root: Path, **entry) -> dict:
    """A register as a person writes it who has looked at every file of `root`."""
    return {rel: {"what": "planted for this test", "hits": hits, **entry} for rel, hits in found(root).items()}


def test_a_new_file_and_a_new_word_in_a_registered_one_both_fail(tmp_path):
    _planted(tmp_path, {"services/a/server.py": LISTENER})
    register = _look(tmp_path, listens=True)
    assert register_faults(tmp_path, register) == []
    _planted(tmp_path, {"services/a/server.py": LISTENER + "HTTPServer(('', 1), None)\n"})
    assert len(register_faults(tmp_path, register)) == 1, "a second listener in a registered file"
    _planted(tmp_path, {"services/a/server.py": LISTENER, "tools/b.py": "import uvicorn\n"})
    assert len(register_faults(tmp_path, register)) == 1, "a new file"
    (tmp_path / "services/a/server.py").unlink()
    assert len(register_faults(tmp_path, register)) == 2, "a registered file that is gone"


def test_a_listener_must_call_the_decision_and_a_comment_is_no_call(tmp_path):
    canonical = CANONICAL.read_text()
    _planted(tmp_path, {"a/server.py": LISTENER, "a/listen_policy.py": canonical})
    register = _look(tmp_path, listens=True)
    register.pop("a/listen_policy.py", None)
    assert decision_faults(tmp_path, register, canonical) == []
    _planted(tmp_path, {"a/server.py": "# listen_host(None), warn_if_open()\nfrom http.server import HTTPServer\nHTTPServer(('', 1), None)\n"})
    assert len(decision_faults(tmp_path, register, canonical)) == 1


@pytest.mark.parametrize("text", [
    CANONICAL.read_text().replace('"127.0.0.1"', '"0.0.0.0"'), CANONICAL.read_text() + "\nlisten_host = str\n",
    "listen_host = lambda host: host or ''\n", "from mine import pick as listen_host\n"], ids=["altered", "replaced-below", "lambda", "as"])
def test_a_decision_of_its_own_fails(tmp_path, text):
    _planted(tmp_path, {"a/policy.py": text})
    assert len(decision_faults(tmp_path, {}, CANONICAL.read_text())) == 1


@pytest.mark.parametrize("source", [
    "import uvicorn\nuvicorn.run(app, host='x')\n", "from uvicorn import run\nrun('a:app')\n", "s.bind(addr)\n", "s.listen()\n",
    "from aiohttp import web\nweb.run_app(a)\n", "loop.create_server(p, '', 1)\n", "asyncio.start_server(h, '', 1)\n",
    "from http.server import ThreadingHTTPServer as S\nS(a, b)\n", "from wsgiref.simple_server import make_server\n",
    "from xmlrpc.server import SimpleXMLRPCServer as X\n", "getattr(s, 'bind')(a)\n", "app.run(host='x')\n", "from flask import Flask\n",
    "subprocess.run(['python3', '-m', 'http.server'])\n", "os.system('python3 -m http.server 80')\n", "__import__('socketserver')\n",
    "from multiprocessing.connection import Listener\n", "reactor.listenTCP(80, f)\n", "d = {'host': '0.0.0.0'}\n"])
def test_the_words_cover_each_way_to_open_a_port(source):
    assert python_hits(source)


def test_a_published_port_or_a_host_in_a_container_file_is_seen_and_a_changed_address_is_new(tmp_path):
    compose = "services:\n  a:\n    image: a\n    ports:\n      - \"127.0.0.1:80:80\"\n    environment:\n      - A_HOST=127.0.0.1\n"
    _planted(tmp_path, {"x/compose.prod.yaml": compose, "x/Dockerfile.dev": "FROM a\nENV A_HOST 127.0.0.1\nEXPOSE 80\n"})
    register = _look(tmp_path)
    assert {k: sum(v["hits"].values()) for k, v in register.items()} == {"x/compose.prod.yaml": 3, "x/Dockerfile.dev": 2}
    _planted(tmp_path, {"x/compose.prod.yaml": compose.replace("127.0.0.1:80", "80", 1)})
    assert len(register_faults(tmp_path, register)) == 1


# ---- the decision itself ---------------------------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def policy():
    """The file as a service loads its copy: by itself, with no package around it."""
    spec = importlib.util.spec_from_file_location("listen_policy_alone", CANONICAL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_nothing_set_means_this_machine(policy):
    assert [policy.listen_host(h) for h in (None, "", "  ", "\t\n")] == ["127.0.0.1"] * 4
    assert policy.listen_host(" 192.0.2.10 ") == "192.0.2.10"


@pytest.mark.parametrize("host", [b"0.0.0.0", ["127.0.0.1"], ("", ), [], 0, False])
def test_a_host_that_is_no_text_is_refused_in_plain_words(policy, host):
    with pytest.raises(TypeError, match="the host to listen on must be a text or None"):
        policy.listen_host(host)


def test_one_line_says_who_can_reach_it(policy, caplog):
    caplog.set_level(logging.INFO)
    for quiet in ("127.0.0.1", "127.1.2.3", "::1", "localhost"):
        assert policy.warn_if_open("demo", quiet, 9, "DEMO_HOST") is False
    assert {r.levelno for r in caplog.records} == {logging.INFO} and "DEMO_HOST" in caplog.text
    for open_ in ("0.0.0.0", "::", "192.0.2.10", "example.test", "*"):
        caplog.clear()
        assert policy.warn_if_open("demo", open_, 9) is True
        [record] = caplog.records
        assert record.levelno == logging.WARNING and f"demo listens on {open_}:9" in record.getMessage()
        assert "no login" in record.getMessage()


def test_the_line_says_no_login_only_when_no_token_is_set(policy, caplog):
    policy.warn_if_open("demo", "0.0.0.0", 9, token_set=True)
    [record] = caplog.records
    assert record.levelno == logging.WARNING and "token" in record.getMessage() and "no login" not in record.getMessage()
