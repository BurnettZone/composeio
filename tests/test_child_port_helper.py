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
    ("fingerprint_template_store/server.py", {"FINGERPRINT_TEMPLATE_STORE_HOST": "127.0.0.1",
                                              "FINGERPRINT_TEMPLATE_STORE_PORT": "0"}, r"listening on [\w.:-]+:(\d+)"),
])
def test_a_standalone_service_asked_for_port_0_logs_the_port_it_bound_and_accepts_there(service, env, pattern, tmp_path):
    env = dict(os.environ, **env, COMPOSEIO_DATA_DIR=str(tmp_path / "data"), COMPOSEIO_HUB_DIR=str(tmp_path / "hub"),
               FINGERPRINT_TEMPLATE_STORE_DATA_DIR=str(tmp_path / "fp"))
    proc = _cp.spawn([PY, str(REPO / "services" / service)], env=env)
    out = _cp.ChildPort(proc, pattern)
    try:
        port = out.wait_port(timeout=30)
        assert port > 0, f"the service logged port 0, not the port it bound:\n{out.output()}"
        with socket.create_connection(("127.0.0.1", port), timeout=5):
            pass   # accepted: the port it names is the port that listens
    finally:
        _cp.stop(proc)


# --- every failure while the child runs shows the child's output (the one mechanism: ChildPort as a context manager) ---

def _held_child():
    return _child("import time; print('child-said-this', flush=True); print('x listening on 127.0.0.1:5', flush=True); time.sleep(60)")


def test_an_assertion_in_the_block_comes_back_with_the_childs_output():
    proc = _held_child()
    with pytest.raises(_cp.ChildFailure) as e:
        with _cp.ChildPort(proc, r"listening on [\w.:-]+:(\d+)") as out:
            out.wait_port(timeout=10)
            assert 1 == 2, "the test's own words"
    assert "the test's own words" in str(e.value) and "child-said-this" in str(e.value)
    assert proc.poll() is not None, "leaving the block must stop the child"


def test_a_timeout_in_the_block_comes_back_with_the_childs_output():
    import subprocess
    proc = _child("import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ignoring-sigterm', flush=True); "
                  "print('x listening on 127.0.0.1:5', flush=True); time.sleep(60)")
    with pytest.raises(_cp.ChildFailure) as e:
        with _cp.ChildPort(proc, r"listening on [\w.:-]+:(\d+)") as out:
            out.wait_port(timeout=10)
            proc.terminate()
            proc.wait(timeout=0.5)   # raises TimeoutExpired: the child ignores SIGTERM
    assert isinstance(e.value.__cause__, subprocess.TimeoutExpired)
    assert "ignoring-sigterm" in str(e.value) and "TimeoutExpired" in str(e.value)
    assert proc.poll() is not None, "a child that ignores SIGTERM must still be killed"


def test_a_block_that_succeeds_raises_nothing_and_stops_the_child():
    proc = _held_child()
    with _cp.ChildPort(proc, r"listening on [\w.:-]+:(\d+)") as out:
        assert out.wait_port(timeout=10) == 5
    assert proc.poll() is not None


def test_a_failure_that_already_carries_the_output_is_not_wrapped_twice():
    proc = _child("import sys; print('only-once', flush=True); sys.exit(2)")
    with pytest.raises(_cp.ChildPortError) as e:
        with _cp.ChildPort(proc, r"listening on [\w.:-]+:(\d+)") as out:
            out.wait_port(timeout=10)
    assert str(e.value).count("only-once") == 1


def test_a_child_that_logs_a_failed_start_but_lives_on_is_reported_at_once():
    proc = _child("import time; print('HTTP face failed to start: Address already in use', flush=True); time.sleep(60)")
    with _cp.ChildPort(proc, r"listening on [\w.:-]+:(\d+)") as out:
        with pytest.raises(_cp.ChildPortError) as e:
            out.wait_port(timeout=10, fail_on=r"failed to start")
    assert "Address already in use" in str(e.value)


@pytest.mark.parametrize("module, cls, args", [
    ("test_storage_consolidation.py", "_Server", ()),
    ("test_bus_storage_blob_denylist.py", "_Server", ()),
    ("test_storage_consolidation_bringup.py", "_StoreOnBus", (1,)),     # a broker port nobody holds: only the HTTP face is used
    ("test_storage_consolidation_bringup.py", "_StoreOnBusNoAcn", ()),
])
def test_the_converted_service_helpers_show_the_childs_output_when_the_body_fails(module, cls, args, tmp_path):
    """The three converted test files: a failing assertion AFTER the start (not only a failed start) carries the output."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("planted_" + module[:-3], REPO / "tests" / module)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with pytest.raises(_cp.ChildFailure) as e:
        with getattr(mod, cls)(tmp_path / "data", *args):
            assert False, "planted failure after the start"
    assert "planted failure after the start" in str(e.value)
    assert "listening on" in str(e.value), "the child's own output is missing from the failure"


def test_print_services_asked_for_port_0_logs_the_port_it_bound_and_accepts_there(tmp_path):
    """print_services is a package (run with -m); its MQTT broker is a dead port, so it runs HTTP-only."""
    env = dict(os.environ, PRINT_SERVICES_HOST="127.0.0.1", PRINT_SERVICES_PORT="0",
               COMPOSEIO_MQTT_URL="mqtt://127.0.0.1:9", PRINT_SERVICES_HP_IP="192.0.2.77",
               PYTHONPATH=os.pathsep.join([str(REPO / "services"), str(REPO / "python"), os.environ.get("PYTHONPATH", "")]))
    proc = _cp.spawn([PY, "-m", "print_services"], env=env, cwd=str(tmp_path))
    out = _cp.ChildPort(proc, r"print_services listening on [\w.:-]+:(\d+)")
    with out:
        port = out.wait_port(timeout=30)
        assert port > 0, "print_services logged port 0, not the port it bound"
        with socket.create_connection(("127.0.0.1", port), timeout=5):
            pass
