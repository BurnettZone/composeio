"""Learn the port a CHILD server bound, from the child itself ([CXC-NL-HTTP-BIND-NAME-LOOKUP]).

A test that starts a server as a subprocess must not pick its port by binding port 0 and closing the socket: the
port is free only for an instant, and a foreign holder that took it is indistinguishable from a slow start. The test
configures port 0 instead; the server binds it and logs the port it got; the test reads that line.

Loaded by explicit path (see the note in tests/conftest.py), never through sys.path:

    spec = importlib.util.spec_from_file_location("_composeio_child_port", REPO / "tests" / "_child_port.py")

``ChildPort`` drains the child's stdout (merged stderr) on a thread for the child's whole life, so a chatty child can
never block on a full pipe, keeps ALL of it, and puts it in every failure message.
"""
from __future__ import annotations

import re
import subprocess
import sys
import threading
import time
from pathlib import Path


class ChildPortError(RuntimeError):
    """The child did not report a port. The message carries the child's output."""


def spawn(argv, *, env=None, cwd=None) -> subprocess.Popen:
    """Start ``argv`` with stdout and stderr merged into one pipe (read it with ``ChildPort``)."""
    return subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


class ChildPort:
    """Keep a child's output and wait for the line that names the port it bound.

    ``pattern`` is a regex with ONE group: the port digits (for example ``r"listening on [\\d.]+:(\\d+)"``).
    """

    def __init__(self, proc: subprocess.Popen, pattern: str):
        self.proc = proc
        self._re = re.compile(pattern)
        self._lines: list[str] = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._drain, name="child-output", daemon=True)
        self._thread.start()

    def _drain(self) -> None:
        for raw in iter(self.proc.stdout.readline, b""):
            with self._lock:
                self._lines.append(raw.decode("utf-8", "replace"))

    def output(self) -> str:
        with self._lock:
            return "".join(self._lines)

    def _find(self):
        m = self._re.search(self.output())
        return int(m.group(1)) if m else None

    def wait_port(self, timeout: float = 20.0) -> int:
        """The port the child reported. Fails at once if the child exits first; never returns a guess."""
        deadline = time.monotonic() + timeout
        while True:
            port = self._find()
            if port is not None:
                return port
            rc = self.proc.poll()
            if rc is not None:
                self._thread.join(2.0)
                port = self._find()  # a last line written just before the exit
                if port is not None:
                    return port
                raise ChildPortError(f"the child exited (rc={rc}) before it reported a port; its output:\n{self.output()}")
            if time.monotonic() >= deadline:
                raise ChildPortError(f"the child reported no port within {timeout:.0f}s; its output so far:\n{self.output()}")
            time.sleep(0.02)


def wait_port_in_file(proc: subprocess.Popen, log_path, pattern: str, timeout: float = 20.0) -> int:
    """Same, for a child whose output goes to a FILE (a chatty child that must not fill a pipe)."""
    rx = re.compile(pattern)
    deadline = time.monotonic() + timeout
    path = Path(log_path)

    def text() -> str:
        try:
            return path.read_text(errors="replace")
        except OSError:
            return ""

    while True:
        m = rx.search(text())
        if m:
            return int(m.group(1))
        rc = proc.poll()
        if rc is not None:
            m = rx.search(text())
            if m:
                return int(m.group(1))
            raise ChildPortError(f"the child exited (rc={rc}) before it reported a port; its log:\n{text()}")
        if time.monotonic() >= deadline:
            raise ChildPortError(f"the child reported no port within {timeout:.0f}s; its log so far:\n{text()}")
        time.sleep(0.02)


def stop(proc: subprocess.Popen, grace: float = 5.0) -> None:
    """Terminate a child, then kill it if it does not exit."""
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=grace)


if __name__ == "__main__":  # pragma: no cover - a hand check: python3 tests/_child_port.py
    sys.exit("this module is a test helper; run tests/test_child_port_helper.py")
