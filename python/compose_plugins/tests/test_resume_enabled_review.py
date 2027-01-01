"""resume(): a plug-in that ends its own start with SystemExit is a failed start;
whatever an attempt started is stopped before a failure is reported; ui_state follows the run;
and the guards inside resume that no other test noticed.
"""
from __future__ import annotations

from pathlib import Path

import pytest

import compose_plugins.runner as runner
from test_resume_enabled import (D, Host, do_install, enabled_host, files, plugin_source, stack,
                                 untouched)
from test_v05_ui_process import free_port, ping_answered
from wave2_helpers import pongs, told

from compose_plugins.lifecycle import TransitionRefused

LEVELS = ["inprocess", "subprocess"]


# =========================================================================== #
# SystemExit from the plug-in is a failed start; KeyboardInterrupt goes through
# =========================================================================== #
@pytest.mark.parametrize("level", LEVELS)
def test_a_plugin_that_exits_at_import_is_a_failed_start(tmp_path, level):
    host, pm = enabled_host(tmp_path, level, "closed", ui=False)
    (pm._code_root(pm.record(D)) / "hello_world" / "plugin.py").write_text(
        "import sys\nsys.exit('needs a newer thing')\n")
    before = files(host.state_root)
    status = pm.resume(D)                                  # does not raise
    assert status.startswith("failed(") and "needs a newer thing" in status, status
    told(pm)
    assert pm.status(D) == status and host.statuses[-1] == (D, status)
    assert pm.state(D) == "enabled" and pm.running(D) is None
    untouched(host, before)


@pytest.mark.parametrize("level", LEVELS)
def test_a_plugin_that_exits_in_start_is_a_failed_start_and_resume_works_once_it_is_corrected(
        tmp_path, monkeypatch, level):
    host, pm = enabled_host(tmp_path, level, "closed", ui=False)
    monkeypatch.setenv("RESUME_EXIT", "1")
    before = files(host.state_root)
    status = pm.resume(D)                                  # does not raise
    assert status.startswith("failed(") and pm.status(D) == status, status
    told(pm)
    assert host.statuses[-1] == (D, status) and pm.state(D) == "enabled"
    assert pm.running(D) is None or level == "subprocess"
    untouched(host, before)
    monkeypatch.delenv("RESUME_EXIT")                      # the plug-in is corrected
    assert pm.resume(D) == "running", "a later resume must start it, not answer 'stopped'"
    assert ping_answered(host, D)
    pm.disable(D, operator="op")
    assert pm.state(D) == "disabled"


@pytest.mark.parametrize("raised", ["exit", "error"])
def test_a_stop_that_raises_in_the_clearing_of_a_failed_attempt_is_a_failed_start_and_leaves_nothing(
        tmp_path, monkeypatch, raised):
    host, pm = enabled_host(tmp_path, "inprocess", "closed", ui=False)
    monkeypatch.setenv("RESUME_HEALTH", "1")
    assert pm.resume(D).startswith("failed(health_reason raised")
    monkeypatch.delenv("RESUME_HEALTH")
    monkeypatch.setenv("RESUME_STOPEXIT", raised)
    status = pm.resume(D)                                  # the old attempt's stop raises
    assert status.startswith("failed(") and "no stop" in status, status
    assert pm.running(D) is None and pm.state(D) == "enabled"
    monkeypatch.delenv("RESUME_STOPEXIT")
    assert pm.resume(D) == "running"
    assert len(pongs(host.bus())) == 1, "the old instance's subscriptions were left"


def test_a_keyboard_interrupt_goes_through_and_leaves_no_attempt(tmp_path, monkeypatch):
    host, pm = enabled_host(tmp_path, "inprocess", "closed", ui=False)
    monkeypatch.setenv("RESUME_INTERRUPT", "1")
    with pytest.raises(KeyboardInterrupt):
        pm.resume(D)
    assert pm.running(D) is None and pm.state(D) == "enabled"
    monkeypatch.delenv("RESUME_INTERRUPT")
    assert pm.resume(D) == "running"


# =========================================================================== #
# whatever was started is stopped before a failure is reported
# =========================================================================== #
class SinkHost(Host):
    """A host whose status sink fails once, when the plug-in reports running."""

    __test__ = False
    broken = True

    def publish_status(self, domain, status):
        if self.broken and status == "running":
            self.broken = False
            raise RuntimeError("sink down")
        super().publish_status(domain, status)


def test_a_failure_of_the_status_sink_after_the_start_leaves_no_copy_running(tmp_path):
    host, pm = enabled_host(tmp_path, "inprocess", "closed", ui=False, cls=SinkHost)
    status = pm.resume(D)
    assert status == "failed(RuntimeError: sink down)", status
    assert pm.running(D) is None, "an attempt that failed is still held"
    assert pongs(host.bus(), expect=0) == [], "the plug-in still answers"
    assert pm.disable(D, operator="op") == "stopped"
    assert pongs(host.bus(), expect=0) == [], "disable did not reach the plug-in"
    pm.enable(D, operator="op")
    assert len(pongs(host.bus())) == 1                     # exactly one instance


@pytest.mark.parametrize("raised", ["exit", "error"])
def test_a_start_that_fails_while_its_stop_also_raises_is_reported_and_leaves_nothing(
        tmp_path, monkeypatch, raised):
    host, pm = enabled_host(tmp_path, "inprocess", "closed", ui=False, cls=SinkHost)
    monkeypatch.setenv("RESUME_STOPEXIT", raised)          # the sink fails after the start
    status = pm.resume(D)                                  # then the stop raises as well
    assert status == "failed(RuntimeError: sink down)", status
    assert pm.running(D) is None and pm.state(D) == "enabled"
    monkeypatch.delenv("RESUME_STOPEXIT")
    assert pongs(host.bus(), expect=0) == [], "the plug-in still answers"
    assert pm.resume(D) == "running"
    assert len(pongs(host.bus())) == 1


def test_a_run_left_stopped_by_an_enable_that_ended_in_system_exit_is_started_by_resume(
        tmp_path, monkeypatch):
    host, pm = stack(Path(tmp_path) / "state", "inprocess")
    do_install(pm, plugin_source(tmp_path, "src", ui=False))
    monkeypatch.setenv("RESUME_EXIT", "1")
    with pytest.raises(SystemExit):
        pm.enable(D, operator="op")                        # leaves a stopped attempt
    assert pm.state(D) == "enabled" and pm.status(D) == "stopped"
    monkeypatch.delenv("RESUME_EXIT")
    assert pm.resume(D) == "running", "a stopped attempt is not 'already started'"
    assert len(pongs(host.bus())) == 1


def test_a_start_that_raises_outright_leaves_no_attempt_in_the_manager(tmp_path, monkeypatch):
    host, pm = enabled_host(tmp_path, "subprocess", "closed", ui=False)

    def refuse(self):
        raise runner.RunnerRefused("no link")
    monkeypatch.setattr(runner.SubprocessPlugin, "start", refuse)
    status = pm.resume(D)
    assert status.startswith("failed(") and "no link" in status, status
    assert pm.running(D) is None and pm.instantiations == 1


# =========================================================================== #
# ui_state speaks of the plug-in that runs
# =========================================================================== #
def test_ui_state_goes_by_the_level_of_the_run_when_resume_runs_at_another_level_than_recorded(
        tmp_path):
    port = free_port()
    host, pm = enabled_host(tmp_path, "inprocess", "closed", ui=True, ports=[port],
                            second_level="subprocess")
    assert pm.record(D)["runs_as"] == "inprocess"
    assert pm.ui_state(D) == "unavailable-inprocess"       # nothing runs: the record speaks
    before = files(host.state_root)
    assert pm.resume(D) == "running"
    assert pm.ui_port(D) == port
    assert pm.ui_state(D) == "running"
    assert pm.record(D)["runs_as"] == "inprocess"          # and nothing was written
    untouched(host, before)
    pm.disable(D, operator="op")
    assert pm.ui_state(D) == "unavailable-inprocess"       # no run any more: the record again


# =========================================================================== #
# the guards inside resume that no other test noticed
# =========================================================================== #
def test_the_refusal_of_resume_says_it_is_allowed_only_from_enabled(tmp_path):
    host, pm = stack(tmp_path / "state", "inprocess")
    do_install(pm, plugin_source(tmp_path, "src", ui=False))
    with pytest.raises(TransitionRefused) as ei:
        pm.resume(D)
    assert "resume REFUSED" in str(ei.value) and "['enabled']" in str(ei.value)


def test_a_degraded_plugin_is_started_already_and_resume_does_not_restart_it(tmp_path):
    host, pm = stack(tmp_path / "state", "inprocess")
    do_install(pm, plugin_source(tmp_path, "src", ui=False))
    pm.configure(D, {"greeting": ""}, operator="op")        # health_reason: "empty greeting"
    assert pm.enable(D, operator="op") == "degraded(empty greeting)"
    told(pm)
    run, statuses = pm.running(D), list(host.statuses)
    assert pm.resume(D) == "degraded(empty greeting)"
    assert pm.running(D) is run and pm.instantiations == 1 and host.statuses == statuses


def test_a_failed_attempt_is_cleared_before_the_retry_so_one_instance_answers(tmp_path, monkeypatch):
    host, pm = enabled_host(tmp_path, "inprocess", "closed", ui=False)
    monkeypatch.setenv("RESUME_HEALTH", "1")
    assert pm.resume(D).startswith("failed(health_reason raised")
    old = pm.running(D)
    monkeypatch.delenv("RESUME_HEALTH")
    assert pm.resume(D) == "running"
    assert pm.running(D) is not old and old._stop.is_set(), "the failed attempt was not stopped"
    assert len(pongs(host.bus())) == 1
