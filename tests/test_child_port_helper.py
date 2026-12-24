"""The helper a test uses to learn the port a CHILD server bound ([CXC-NL-HTTP-BIND-NAME-LOOKUP]), and the
standalone services that report it: each one asked for port 0 logs the port it really got, and that port accepts."""
from __future__ import annotations

import os
import socket
import sys
import tempfile
from pathlib import Path

import pytest

_cp = sys.modules["_composeio_child_port"]   # registered by tests/conftest.py
REPO = Path(__file__).resolve().parent.parent
PY = sys.executable


def _child(code: str):
    return _cp.spawn([PY, "-u", "-c", code])


def test_reports_the_port_from_the_childs_log_line():
    proc = _child("import time; print('noise'); print('x listening on 127.0.0.1:43210', flush=True); time.sleep(30)")
    try:
        assert _cp.ChildPort(proc, r"listening on [\w.:-]+:(\d+)").wait_port(timeout=10) == 43210
    finally:
        _cp.stop(proc)


def test_a_child_that_exits_first_fails_at_once_and_shows_its_output():
    proc = _child("import sys; print('Address already in use', flush=True); sys.exit(3)")
    with pytest.raises(_cp.ChildPortError) as e:
        _cp.ChildPort(proc, r"listening on [\w.:-]+:(\d+)").wait_port(timeout=10)
    assert "rc=3" in str(e.value) and "Address already in use" in str(e.value)


def test_a_silent_child_times_out_loudly_and_never_yields_a_guess():
    proc = _child("import time; print('starting', flush=True); time.sleep(30)")
    try:
        with pytest.raises(_cp.ChildPortError) as e:
            _cp.ChildPort(proc, r"listening on [\w.:-]+:(\d+)").wait_port(timeout=0.5)
        assert "no port within" in str(e.value) and "starting" in str(e.value)
    finally:
        _cp.stop(proc)


def test_a_chatty_child_never_blocks_on_a_full_pipe():
    proc = _child("import time\nfor i in range(20000): print('line', i)\nprint('listening on 127.0.0.1:777', flush=True)\n"
                  "time.sleep(30)")
    try:
        assert _cp.ChildPort(proc, r"listening on [\w.:-]+:(\d+)").wait_port(timeout=20) == 777
    finally:
        _cp.stop(proc)


def test_file_variant_reads_the_port_and_reports_an_early_exit():
    with tempfile.TemporaryDirectory() as d:
        log = Path(d) / "child.log"
        with open(log, "w") as fh:
            import subprocess
            proc = subprocess.Popen([PY, "-u", "-c", "import time; print('Hub API listening on port 4242', flush=True); time.sleep(30)"],
                                    stdout=fh, stderr=subprocess.STDOUT)
            try:
                assert _cp.wait_port_in_file(proc, log, r"listening on port (\d+)", timeout=10) == 4242
            finally:
                _cp.stop(proc)
        with open(log, "w") as fh:
            proc = subprocess.Popen([PY, "-c", "import sys; print('boom'); sys.exit(1)"], stdout=fh, stderr=subprocess.STDOUT)
            with pytest.raises(_cp.ChildPortError) as e:
                _cp.wait_port_in_file(proc, log, r"listening on port (\d+)", timeout=10)
            assert "boom" in str(e.value)


@pytest.mark.parametrize("service, env, pattern", [
    ("bus_storage/server.py", {"COMPOSEIO_HOST": "127.0.0.1", "COMPOSEIO_PORT": "0"}, r"listening on [\w.:-]+:(\d+)"),
    ("coordination_relay/server.py", {"RELAY_HOST": "127.0.0.1", "RELAY_PORT": "0"}, r"listening on [\w.:-]+:(\d+)"),
    ("service_hub/hub.py", {"COMPOSEIO_HUB_HOST": "127.0.0.1", "COMPOSEIO_HUB_PORT": "0",
                            "COMPOSEIO_STORAGE_URL": "http://127.0.0.1:9"}, r"Hub API listening on port (\d+)"),
])
def test_a_standalone_service_asked_for_port_0_logs_the_port_it_bound_and_accepts_there(service, env, pattern, tmp_path):
    env = dict(os.environ, **env, COMPOSEIO_DATA_DIR=str(tmp_path / "data"), COMPOSEIO_HUB_DIR=str(tmp_path / "hub"))
    proc = _cp.spawn([PY, str(REPO / "services" / service)], env=env)
    out = _cp.ChildPort(proc, pattern)
    try:
        port = out.wait_port(timeout=30)
        assert port > 0, f"the service logged port 0, not the port it bound:\n{out.output()}"
        with socket.create_connection(("127.0.0.1", port), timeout=5):
            pass   # accepted: the port it names is the port that listens
    finally:
        _cp.stop(proc)
