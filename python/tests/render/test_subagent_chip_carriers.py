"""Subagent chips must follow the task through every record shape the harness writes.

[SPEC:CXC-IC-STREAMS] chip-lifecycle CARRIERS / RESUME / HEARTBEAT / RESTART-REPLAY invariant
(spec 34, acceptance IC-C29).  A fifth "chips miss the end of a task" report, measured on session
transcripts: 231 of 515 subagent dispatches ended with no `type=user` notification record, only a
`queue-operation` and (mid-turn) an `attachment`/`queued_command` record.

Every record below is SYNTHETIC: invented ids, invented descriptions, the harness's record SHAPES only.
No text from any real session is in this file.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

_PKG_ROOT = Path(__file__).resolve().parents[2]
if str(_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(_PKG_ROOT))
_PUB = Path(__file__).resolve().parents[3] / "compose_projects" / "intelligence" / "publisher"
if str(_PUB) not in sys.path:
    sys.path.insert(0, str(_PUB))

import transcript_publisher as tp                              # noqa: E402
from composeio.render.widgets import SubagentLedgerWidget      # noqa: E402
from composeio.render.widgets import subagent_ledger as sl     # noqa: E402

NS = tp.NS_SUBAGENTS
T0 = "2026-01-01T10:00:00.000Z"
T1 = "2026-01-01T10:05:00.000Z"
T2 = "2026-01-01T10:10:00.000Z"


# ---- synthetic record builders (shapes only) ---------------------------------------------------

def dispatch(tuid="toolu_A", desc="Synthetic job A", ts=T0, name="Agent"):
    return {"type": "assistant", "timestamp": ts, "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": tuid, "name": name,
         "input": {"description": desc, "subagent_type": "general-purpose", "model": "opus"}}]}}


def ack(tuid="toolu_A", agent="agentA0001", ts=T0):
    return {"type": "user", "timestamp": ts,
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tuid, "content": "launched"}]},
            "toolUseResult": {"isAsync": True, "status": "async_launched", "agentId": agent}}


def notif(tuid="toolu_A", task="agentA0001", status="completed"):
    return ("<task-notification>\n<task-id>%s</task-id>\n<tool-use-id>%s</tool-use-id>\n"
            "<output-file>/synthetic/%s.output</output-file>\n<status>%s</status>\n"
            "<summary>synthetic</summary>\n</task-notification>" % (task, tuid, task, status))


def as_user_str(text, ts):
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": text}}


def as_user_blocks(text, ts):
    return {"type": "user", "timestamp": ts,
            "message": {"role": "user", "content": [{"type": "text", "text": text}]}}


def as_queue_enqueue(text, ts):
    return {"type": "queue-operation", "operation": "enqueue", "timestamp": ts, "content": text}


def as_queue_remove(text, ts):
    return {"type": "queue-operation", "operation": "remove", "timestamp": ts, "content": text,
            "reason": "absorbed_mid_turn"}


def as_attachment(text, ts):
    return {"type": "attachment", "timestamp": ts,
            "attachment": {"type": "queued_command", "prompt": text,
                           "commandMode": "task-notification"}}


CARRIERS = {"user-str": as_user_str, "user-blocks": as_user_blocks,
            "queue-enqueue": as_queue_enqueue, "attachment-queued": as_attachment}


def feed(pub, entries):
    out = []
    for e in entries:
        out += pub.process_entry(e)
    return [p for (ns, p) in out if ns == NS]


def opened(pub):
    pub.process_entry(dispatch())
    pub.process_entry(ack())
    return pub


# ---- point 1 and 2: the end is recognised in every carrier --------------------------------------

@pytest.mark.parametrize("status", ["completed", "failed", "killed", "stopped"])
@pytest.mark.parametrize("carrier", sorted(CARRIERS))
def test_terminal_notification_closes_chip_in_any_carrier(carrier, status):
    pub = opened(tp.TranscriptPublisher())
    ev = feed(pub, [CARRIERS[carrier](notif(status=status), T1)])
    assert [(e["id"], e["status"]) for e in ev] == [("toolu_A", "done")]
    assert ev[0]["dur_s"] == 300.0     # dispatch->notification span is still the real run time


def test_one_notification_in_three_carriers_closes_once():
    pub = opened(tp.TranscriptPublisher())
    n = notif()
    ev = feed(pub, [as_queue_enqueue(n, T1), as_attachment(n, T1), as_queue_remove(n, T1),
                    as_user_str(n, T1)])
    assert [e["status"] for e in ev] == ["done"]


def test_non_terminal_or_unknown_notification_in_new_carrier_changes_nothing():
    pub = opened(tp.TranscriptPublisher())
    assert feed(pub, [as_queue_enqueue(notif(status="running"), T1)]) == []
    assert feed(pub, [as_queue_enqueue(notif(tuid="toolu_unknown"), T1)]) == []   # no phantom chip
    assert feed(pub, [as_queue_enqueue("a plain typed prompt", T1)]) == []
    # the chip is still open, so the real end still closes it
    assert [e["status"] for e in feed(pub, [as_attachment(notif(), T2)])] == ["done"]


# ---- point 3: a resumed subagent reopens a chip --------------------------------------------------

def send_message(tuid="toolu_S", agent="agentA0001", ts=T2):
    return {"type": "assistant", "timestamp": ts, "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": tuid, "name": "SendMessage",
         "input": {"to": agent, "summary": "synthetic follow-up", "message": "synthetic"}}]}}


def resumed_result(tuid="toolu_S", agent="agentA0001", ts=T2):
    return {"type": "user", "timestamp": ts,
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tuid, "content": "ok"}]},
            "toolUseResult": {"success": True, "message": "Resuming agent",
                              "resumedAgentId": agent, "revivedAgentId": agent}}


def test_sendmessage_resume_reopens_chip_and_its_end_closes_it():
    pub = opened(tp.TranscriptPublisher())
    feed(pub, [as_queue_enqueue(notif(), T1)])                       # first run ends
    ev = feed(pub, [send_message(), resumed_result()])
    assert [(e["id"], e["status"]) for e in ev] == [("toolu_S", "dispatched")]
    assert ev[0]["desc"] == "Synthetic job A" and ev[0]["type"] == "general-purpose"
    # the resumed run's notification carries the SendMessage's own tool-use-id
    end = feed(pub, [as_queue_enqueue(notif(tuid="toolu_S", status="killed"), "2026-01-01T10:20:00.000Z")])
    assert [(e["id"], e["status"]) for e in end] == [("toolu_S", "done")]


def test_sendmessage_to_a_running_agent_opens_nothing():
    pub = opened(tp.TranscriptPublisher())
    plain = resumed_result()
    plain["toolUseResult"] = {"success": True, "message": "queued for delivery"}
    assert feed(pub, [send_message(), plain]) == []


# ---- point 4: a running chip survives the 30-minute sweep ---------------------------------------

class _Clock:
    def __init__(self, mp):
        self.t = 1000.0
        mp.setattr(time, "monotonic", lambda: self.t)


def _beat_until(pub, widget, clock, minutes, beat):
    """Advance the monotonic clock minute by minute; the publisher's tick output (if `beat`) is
    delivered to the widget exactly as the bus would, then the widget's clock tick runs."""
    for m in range(1, minutes + 1):
        clock.t += 60.0
        if beat:
            for ns, payload in pub.liveness_events(epoch0 + m * 60.0):
                widget.on_bus_state(ns, payload)
        widget.on_clock_tick(clock.t)


epoch0 = tp._iso_to_epoch(T0)
NOW = epoch0 + 3600.0     # 'now' for replay tests: one hour after the synthetic dispatches


def _widget_with_running_chip(mp):
    clock = _Clock(mp)
    pub = opened(tp.TranscriptPublisher())
    w = SubagentLedgerWidget("w")
    w.on_bus_state(NS, {"type": "general-purpose", "desc": "Synthetic job A",
                        "status": "dispatched", "id": "toolu_A"})
    return pub, w, clock


def test_backstop_still_sweeps_a_chip_nobody_keeps_alive(monkeypatch):
    """Characterisation (true before and after): STALE_S stays a backstop for a LOST done."""
    pub, w, clock = _widget_with_running_chip(monkeypatch)
    _beat_until(pub, w, clock, 31, beat=False)
    assert "toolu_A" not in w._rows


def test_live_subagent_is_not_swept_past_30_minutes(monkeypatch):
    pub, w, clock = _widget_with_running_chip(monkeypatch)
    _beat_until(pub, w, clock, 95, beat=True)           # 95 minutes of a still-running subagent
    assert w._rows["toolu_A"].running
    assert sl._STALE_S == 1800.0                          # the backstop itself is unchanged


def test_heartbeat_is_spaced_distinct_and_stops_when_done():
    pub = opened(tp.TranscriptPublisher())
    assert pub.liveness_events(epoch0 + 60) == []                         # not due yet
    b1 = pub.liveness_events(epoch0 + tp.HEARTBEAT_S + 1)
    assert [(p["id"], p["status"]) for _, p in b1] == [("toolu_A", "dispatched")]
    assert pub.liveness_events(epoch0 + tp.HEARTBEAT_S + 2) == []         # spaced, not every tick
    b2 = pub.liveness_events(epoch0 + 2 * tp.HEARTBEAT_S + 2)
    assert b1[0][1] != b2[0][1]                                           # never absorbed as a repeat
    assert tp.HEARTBEAT_S * 3 < sl._STALE_S
    feed(pub, [as_queue_enqueue(notif(), T1)])
    assert pub.liveness_events(epoch0 + 10 * tp.HEARTBEAT_S) == []        # a done chip never beats


def test_heartbeat_gives_up_on_a_chip_open_beyond_any_real_run():
    """A LOST done must still age out: the beat is bounded, so the STALE_S backstop still has work."""
    pub = opened(tp.TranscriptPublisher())
    assert pub.liveness_events(epoch0 + tp.HEARTBEAT_MAX_RUN_S + 60) == []


# ---- point 5: a restart recovers running chips from the history it skips ------------------------

def _write(path, entries):
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")


def _history():
    return [
        dispatch("toolu_A", "Synthetic job A", T0), ack("toolu_A", "agentA0001", T0),     # still running
        dispatch("toolu_B", "Synthetic job B", T0), ack("toolu_B", "agentB0002", T0),     # ended
        as_queue_enqueue(notif("toolu_B", "agentB0002", "completed"), T1),
        dispatch("toolu_C", "Synthetic job C", T0), ack("toolu_C", "agentC0003", T0),     # killed, mid-turn
        as_queue_enqueue(notif("toolu_C", "agentC0003", "killed"), T1),
        as_attachment(notif("toolu_C", "agentC0003", "killed"), T1),
    ]


def test_restart_replay_publishes_running_chip_for_each_unfinished_dispatch(tmp_path):
    f = tmp_path / "s.jsonl"
    _write(f, _history())
    pub = tp.TranscriptPublisher()
    ev = pub.recover_from_file(str(f), now=NOW)
    assert [(p["id"], p["status"], p["desc"]) for ns, p in ev] == [
        ("toolu_A", "dispatched", "Synthetic job A")]
    # and its later end (a carrier the old tailer would have dropped) closes it
    assert [p["status"] for p in feed(pub, [as_attachment(notif(), T2)])] == ["done"]


def test_restart_replay_keeps_live_state_clean(tmp_path):
    """Replay must not change what the live tail publishes: no narration/activity from history,
    and the narration turn counter starts where a fresh publisher's does."""
    f = tmp_path / "s.jsonl"
    hist = _history() + [{"type": "assistant", "timestamp": T1, "message": {"content": [
        {"type": "text", "text": "synthetic history narration"}]}}]
    _write(f, hist)
    pub = tp.TranscriptPublisher()
    pub.recover_from_file(str(f), now=NOW)
    out = pub.process_entry({"type": "assistant", "timestamp": T2, "message": {"content": [
        {"type": "text", "text": "synthetic live narration"}]}})
    assert [p["turn"] for ns, p in out] == [1]


def test_restart_replay_is_bounded_to_the_seek_point_and_skips_a_torn_tail(tmp_path):
    f = tmp_path / "s.jsonl"
    lines = "".join(json.dumps(e) + "\n" for e in _history())
    f.write_text(lines + '{"type": "queue-operation", "operat', encoding="utf-8")   # torn tail
    pub = tp.TranscriptPublisher()
    ev = pub.recover_from_file(str(f), upto=len(lines.encode()), now=NOW)
    assert [p["id"] for ns, p in ev] == ["toolu_A"]


def test_restart_replay_is_wired_into_the_relay(tmp_path, monkeypatch):
    f = tmp_path / "s.jsonl"
    _write(f, _history())
    sent = []

    class _Bus:
        def publish_state(self, ns, payload, source=None):
            sent.append((ns, payload))

    monkeypatch.setattr(tp.source_bus, "declare", lambda *a, **k: None)
    monkeypatch.setattr(tp.source_bus, "manifest", lambda *a, **k: None)
    relay = tp._Relay(_Bus(), tp.TranscriptPublisher(), "x", False)
    tp._recover_into(relay, str(f), f.stat().st_size, now=NOW)
    assert [p["id"] for ns, p in sent if ns == NS] == ["toolu_A"]


# =================================================================================================
# FIX ROUND 2 (QA report c775008c): every finding has a test here.  Records are synthetic.
# =================================================================================================

def sync_result(tuid="toolu_A", agent="agentA0001", ts=T1):
    """A SYNCHRONOUS completion: no isAsync, status completed (the live reducer closes the chip)."""
    return {"type": "user", "timestamp": ts,
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tuid, "content": "synthetic output"}]},
            "toolUseResult": {"status": "completed", "agentId": agent, "totalTokens": 5}}


def errored_result(tuid="toolu_A", ts=T1):
    """A rejected / errored dispatch: is_error and a plain-string toolUseResult."""
    return {"type": "user", "timestamp": ts,
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tuid, "content": "rejected", "is_error": True}]},
            "toolUseResult": "Error: synthetic rejection"}


def task_status(task="agentA0001", status="running", ts=T2):
    return {"type": "attachment", "timestamp": ts, "attachment": {
        "type": "task_status", "taskId": task, "taskType": "local_agent", "status": status,
        "description": "Synthetic job A"}}


def live_and_replay(tmp_path, entries, now=NOW):
    """The statuses the LIVE reducer ends with, and the chips the replay would publish, for one history."""
    live = tp.TranscriptPublisher()
    feed(live, entries)
    f = tmp_path / "h.jsonl"
    _write(f, entries)
    rep = tp.TranscriptPublisher()
    ev = rep.recover_from_file(str(f), now=now)
    return sorted(live._pending_subagents), sorted(p["id"] for ns, p in ev)


# ---- QA finding 1: the replay reaches every end shape the live path reads --------------------------

END_SHAPES = {
    "synchronous-completion": [dispatch(), sync_result()],
    "errored-dispatch": [dispatch(), errored_result()],
    "async-then-notification": [dispatch(), ack(), as_queue_enqueue(notif(), T1)],
    "async-then-task-status-terminal": [dispatch(), ack(), task_status(status="completed", ts=T1)],
    "task-tool-name": [dispatch(name="Task"), sync_result()],
}


@pytest.mark.parametrize("shape", sorted(END_SHAPES))
def test_replay_leaves_no_phantom_chip_for_any_end_shape(tmp_path, shape):
    live_open, replay_open = live_and_replay(tmp_path, END_SHAPES[shape])
    assert live_open == []
    assert replay_open == live_open        # the SAME reducer reaches the SAME state


def test_replay_equals_live_state_on_a_mixed_history(tmp_path):
    hist = (_history()
            + [dispatch("toolu_D", "Synthetic job D", T0), sync_result("toolu_D", "agentD0004")]
            + [dispatch("toolu_E", "Synthetic job E", T0), errored_result("toolu_E")]
            + [dispatch("toolu_F", "Synthetic job F", T0)])             # dispatched, no result at all
    live_open, replay_open = live_and_replay(tmp_path, hist)
    assert live_open == ["toolu_A", "toolu_F"]
    assert replay_open == live_open


def test_replay_does_not_parse_lines_that_cannot_move_subagent_state(tmp_path, monkeypatch):
    """The prefilter is the cost bound (real transcripts are 100s of MB): narration/tool lines are skipped unparsed."""
    noise = [{"type": "assistant", "timestamp": T0, "message": {"content": [
        {"type": "text", "text": "synthetic noise %d" % i}]}} for i in range(50)]
    f = tmp_path / "n.jsonl"
    _write(f, noise + [dispatch(), ack()])
    seen = []
    real = json.loads
    monkeypatch.setattr(tp.json, "loads", lambda raw, *a, **k: (seen.append(1), real(raw, *a, **k))[1])
    tp.TranscriptPublisher().recover_from_file(str(f), now=NOW)
    assert len(seen) < 10                                           # 2 relevant lines, not 52


# ---- QA finding 2: the cap and the worst-case lifetime are in the spec exactly as the code does them ---

SPEC = Path(__file__).resolve().parents[3] / "corpora" / "platform-specs" / "34-composeux-intelligence-console.lts"


def test_spec_states_the_heartbeat_cap_and_the_worst_case_lost_end():
    text = SPEC.read_text(encoding="utf-8")
    start = text.index("chip-lifecycle CARRIERS, RESUME, HEARTBEAT and RESTART-REPLAY invariant")
    inv = text[start:text.index("\n", start)]
    assert "HEARTBEAT_MAX_RUN_S" in inv and "86400" in inv and "24 h" in inv
    assert "24 h 30 min" in inv                              # the real life of a lost done: cap + STALE_S
    assert "no terminal notification or result" in inv       # the replay sentence names the sync completion
    lc = text[text.index("[CXC-IC-SUBAGENT-LIFECYCLE]"):]
    lc = lc[:lc.index("- one implementation")]
    assert "24 h" in lc and "HEARTBEAT_MAX_RUN_S" in lc      # the backstop sentence says when it really bites
    row = text[text.index("| IC-C29"):]
    row = row[:row.index("\n")]
    assert "24 h" in row


def test_spec_constants_equal_the_code_constants():
    assert tp.HEARTBEAT_S == 300.0 and tp.HEARTBEAT_MAX_RUN_S == 86400.0


# ---- QA finding 3: every wiring the change depends on has a test that goes red without it ------------

class _CaptureBus:
    def __init__(self):
        self.sent = []

    def publish_state(self, ns, payload, source=None):
        self.sent.append((ns, payload))


def _quiet_source_bus(monkeypatch):
    monkeypatch.setattr(tp.source_bus, "declare", lambda *a, **k: None)
    monkeypatch.setattr(tp.source_bus, "manifest", lambda *a, **k: None)


def _relay_with_open_chip(monkeypatch):
    _quiet_source_bus(monkeypatch)
    pub = opened(tp.TranscriptPublisher())
    bus = _CaptureBus()
    relay = tp._Relay(bus, pub, "x", False)
    monkeypatch.setattr(tp.time, "time", lambda: epoch0 + tp.HEARTBEAT_S + 5)
    return relay, bus


@pytest.mark.parametrize("tick", ["idle_tick", "busy_tick"])
def test_both_relay_ticks_beat_a_held_open_chip(monkeypatch, tick):
    relay, bus = _relay_with_open_chip(monkeypatch)
    getattr(relay, tick)()
    beats = [p for ns, p in bus.sent if ns == NS]
    assert [(p["id"], p["status"]) for p in beats] == [("toolu_A", "dispatched")]
    assert "el" in beats[0]


def test_heartbeat_interval_is_at_most_the_spec_300_seconds():
    assert tp.HEARTBEAT_S <= 300.0
    pub = opened(tp.TranscriptPublisher())
    assert pub.liveness_events(epoch0 + 299.0) == []
    assert len(pub.liveness_events(epoch0 + 300.0)) == 1          # due at exactly HEARTBEAT_S, not later


def test_run_replays_history_before_it_tails(tmp_path, monkeypatch):
    import threading
    f = tmp_path / "s.jsonl"
    _write(f, [dispatch("toolu_A", "Synthetic job A", time_iso_now()), ack("toolu_A", "agentA0001")])
    _quiet_source_bus(monkeypatch)
    monkeypatch.setenv("COMPOSEIO_LOCK_DIR", str(tmp_path))      # the relay singleton's lock lands here
    bus = _CaptureBus()
    stop = threading.Event()
    stop.set()                                                    # replay, baseline tick, then stand down
    assert tp.run(str(f), "run-replay-test", "mqtt://127.0.0.1:1", bus=bus, stop=stop) == 0
    assert [p["id"] for ns, p in bus.sent if ns == NS] == ["toolu_A"]


def time_iso_now():
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - 60))


def test_replay_reads_only_the_bytes_before_the_seek_point(tmp_path):
    f = tmp_path / "s.jsonl"
    before = "".join(json.dumps(e) + "\n" for e in _history())
    after = "".join(json.dumps(e) + "\n" for e in [dispatch("toolu_Z", "Synthetic job Z", T1), ack("toolu_Z", "agentZ0009")])
    f.write_text(before + after, encoding="utf-8")                # COMPLETE lines past the seek point
    ev = tp.TranscriptPublisher().recover_from_file(str(f), upto=len(before.encode()), now=NOW)
    assert [p["id"] for ns, p in ev] == ["toolu_A"]               # toolu_Z is the live tail's, never the replay's


def test_replay_stops_inside_a_line_that_straddles_the_seek_point(tmp_path):
    f = tmp_path / "s.jsonl"
    before = "".join(json.dumps(e) + "\n" for e in _history())
    z = json.dumps(dispatch("toolu_Z", "Synthetic job Z", T1)) + "\n"        # a COMPLETE line in the file...
    f.write_text(before + z, encoding="utf-8")
    ev = tp.TranscriptPublisher().recover_from_file(str(f), upto=len(before.encode()) + len(z) // 2, now=NOW)
    assert [p["id"] for ns, p in ev] == ["toolu_A"]                           # ...of which only half lies before the seek point


def test_replay_adopts_the_agent_maps_so_a_later_task_status_opens_no_duplicate(tmp_path):
    f = tmp_path / "s.jsonl"
    _write(f, _history())
    pub = tp.TranscriptPublisher()
    pub.recover_from_file(str(f), now=NOW)
    assert feed(pub, [task_status("agentA0001", "running", T2)]) == []        # same chip, no second one
    ended = feed(pub, [task_status("agentA0001", "completed", T2)])
    assert [(p["id"], p["status"]) for p in ended] == [("toolu_A", "done")]


def test_replay_adopts_the_closed_chips_so_a_late_task_status_cannot_reopen_a_finished_one(tmp_path):
    f = tmp_path / "s.jsonl"
    _write(f, _history())                                           # toolu_B ended in the history
    pub = tp.TranscriptPublisher()
    pub.recover_from_file(str(f), now=NOW)
    assert feed(pub, [task_status("agentB0002", "running", T2)]) == []
    assert "toolu_B" not in pub._pending_subagents and "agentB0002" not in pub._pending_subagents


def test_replay_adopts_agent_info_so_a_resume_after_restart_keeps_its_label(tmp_path):
    f = tmp_path / "s.jsonl"
    _write(f, _history())
    pub = tp.TranscriptPublisher()
    pub.recover_from_file(str(f), now=NOW)
    ev = feed(pub, [send_message(agent="agentB0002"), resumed_result(agent="agentB0002")])
    assert [(p["id"], p["desc"]) for p in ev] == [("toolu_S", "Synthetic job B")]


def test_a_resumed_agent_is_mapped_to_its_new_chip():
    pub = opened(tp.TranscriptPublisher())
    feed(pub, [as_queue_enqueue(notif(), T1), send_message(), resumed_result()])
    assert feed(pub, [task_status("agentA0001", "running", T2)]) == []          # not a second chip
    ended = feed(pub, [task_status("agentA0001", "completed", "2026-01-01T10:30:00.000Z")])
    assert [(e["id"], e["status"]) for e in ended] == [("toolu_S", "done")]     # addressed to the RESUMED chip
    assert pub._pending_subagents == {}


def test_a_repeated_resume_result_while_the_chip_is_open_changes_nothing():
    pub = opened(tp.TranscriptPublisher())
    feed(pub, [as_queue_enqueue(notif(), T1), send_message(), resumed_result()])
    assert feed(pub, [resumed_result(ts="2026-01-01T10:11:00.000Z")]) == []     # no done, no second dispatched
    assert pub._pending_subagents["toolu_S"]["ts_start"] == tp._iso_to_epoch(T2)


def test_replay_recovers_an_agent_known_only_by_task_status(tmp_path):
    f = tmp_path / "s.jsonl"
    _write(f, [task_status("agentQ0007", "running", T1)])
    ev = tp.TranscriptPublisher().recover_from_file(str(f), now=NOW)
    assert [(p["id"], p["status"]) for ns, p in ev] == [("agentQ0007", "dispatched")]


def test_replay_recovers_a_resumed_agent_that_is_still_running(tmp_path):
    f = tmp_path / "s.jsonl"
    _write(f, [dispatch(), ack(), as_queue_enqueue(notif(), T1), send_message(), resumed_result()])
    ev = tp.TranscriptPublisher().recover_from_file(str(f), now=NOW)
    assert [(p["id"], p["desc"]) for ns, p in ev] == [("toolu_S", "Synthetic job A")]


def test_queue_operation_remove_alone_is_not_a_carrier():
    pub = opened(tp.TranscriptPublisher())
    assert feed(pub, [as_queue_remove(notif(), T1)]) == []
    assert "toolu_A" in pub._pending_subagents                    # still open: only an enqueue/user/attachment closes


def test_agent_info_memory_is_bounded(monkeypatch):
    monkeypatch.setattr(tp, "_AGENT_INFO_CAP", 3)
    pub = tp.TranscriptPublisher()
    for i in range(7):
        pub._remember_agent("agent%d" % i, {"type": "t", "desc": "d%d" % i})
    assert list(pub._agent_info) == ["agent4", "agent5", "agent6"]   # the newest three


def test_closed_chip_memory_is_bounded(monkeypatch):
    monkeypatch.setattr(tp, "_CLOSED_CAP", 3)
    pub = tp.TranscriptPublisher()
    for i in range(7):
        pub._mark_closed("c%d" % i)
    assert len(pub._closed) == 3


# ---- QA finding 4: a finished chip is never reopened ---------------------------------------------

def test_task_status_running_after_the_notification_does_not_reopen_the_chip():
    pub = opened(tp.TranscriptPublisher())
    ev = feed(pub, [as_queue_enqueue(notif(), T1), task_status("agentA0001", "running", T2)])
    assert [(e["id"], e["status"]) for e in ev] == [("toolu_A", "done")]
    assert pub._pending_subagents == {}


def test_task_status_running_after_a_terminal_task_status_does_not_reopen_the_chip():
    pub = opened(tp.TranscriptPublisher())
    ev = feed(pub, [task_status("agentA0001", "completed", T1), task_status("agentA0001", "running", T2)])
    assert [(e["id"], e["status"]) for e in ev] == [("toolu_A", "done")]
    assert pub._pending_subagents == {}


def test_task_status_running_after_a_synchronous_completion_does_not_reopen_the_chip():
    pub = tp.TranscriptPublisher()
    ev = feed(pub, [dispatch(), sync_result(), task_status("agentA0001", "running", T2)])
    assert [(e["id"], e["status"]) for e in ev if e["status"] == "done"] == [("toolu_A", "done")]
    assert pub._pending_subagents == {}


def test_a_genuine_resume_after_a_finished_chip_still_reopens_it():
    """The guard against reopening must not swallow a REAL new running period."""
    pub = opened(tp.TranscriptPublisher())
    feed(pub, [as_queue_enqueue(notif(), T1)])
    ev = feed(pub, [send_message(), resumed_result()])
    assert [(e["id"], e["status"]) for e in ev] == [("toolu_S", "dispatched")]


# ---- QA finding 5: a resumed SYNCHRONOUS agent keeps its label ------------------------------------

def test_resume_of_a_synchronous_agent_inherits_type_and_desc():
    pub = tp.TranscriptPublisher()
    ev = feed(pub, [dispatch(), sync_result(), send_message(), resumed_result()])
    reopened = [e for e in ev if e["status"] == "dispatched"][-1]
    assert reopened["id"] == "toolu_S"
    assert reopened["desc"] == "Synthetic job A" and reopened["type"] == "general-purpose"


# ---- QA finding 6: the other ways to a wrong chip ----------------------------------------------

def test_resume_while_the_original_end_was_lost_closes_the_old_chip():
    """P6: the agent cannot be in two running periods; resuming it ends the one whose notification was lost."""
    pub = opened(tp.TranscriptPublisher())
    ev = feed(pub, [send_message(), resumed_result()])
    assert [(e["id"], e["status"]) for e in ev] == [("toolu_A", "done"), ("toolu_S", "dispatched")]
    assert list(pub._pending_subagents) == ["toolu_S"]


def test_a_repeated_resume_result_after_its_end_does_not_reopen_the_chip():
    pub = opened(tp.TranscriptPublisher())
    feed(pub, [as_queue_enqueue(notif(), T1), send_message(), resumed_result()])
    feed(pub, [as_queue_enqueue(notif(tuid="toolu_S"), T2)])
    assert feed(pub, [resumed_result()]) == []
    assert pub._pending_subagents == {}


@pytest.mark.parametrize("carrier", sorted(CARRIERS))
def test_a_notification_without_a_status_closes_nothing(carrier):
    """The spec speaks of a TERMINAL status; a status-less record is not one."""
    pub = opened(tp.TranscriptPublisher())
    bare = notif().replace("<status>completed</status>\n", "<event>progress</event>\n")
    assert feed(pub, [CARRIERS[carrier](bare, T1)]) == []
    assert "toolu_A" in pub._pending_subagents


@pytest.mark.parametrize("carrier", ["queue-enqueue", "attachment-queued"])
def test_human_text_that_quotes_a_notification_is_not_a_notification(carrier):
    pub = opened(tp.TranscriptPublisher())
    assert feed(pub, [CARRIERS[carrier]("please look at this: " + notif(), T1)]) == []
    assert "toolu_A" in pub._pending_subagents


@pytest.mark.parametrize("carrier", sorted(CARRIERS))
def test_two_notifications_in_one_record_close_both_chips(carrier):
    pub = tp.TranscriptPublisher()
    feed(pub, [dispatch("toolu_A", "Synthetic job A", T0), ack("toolu_A", "agentA0001"),
               dispatch("toolu_B", "Synthetic job B", T0), ack("toolu_B", "agentB0002")])
    both = notif("toolu_A", "agentA0001") + "\n" + notif("toolu_B", "agentB0002", "failed")
    ev = feed(pub, [CARRIERS[carrier](both, T1)])
    assert sorted((e["id"], e["status"]) for e in ev) == [("toolu_A", "done"), ("toolu_B", "done")]


# ---- QA finding 7: replay memory, error handling, age ---------------------------------------------

def test_replay_streams_the_file_and_never_reads_it_whole(tmp_path, monkeypatch):
    f = tmp_path / "big.jsonl"
    _write(f, _history() + [{"type": "assistant", "timestamp": T0, "message": {"content": [
        {"type": "text", "text": "x" * 20000}]}} for _ in range(40)])        # ~800 KB, short lines
    widest = []
    real_open = open

    class _Spy:
        def __init__(self, fh):
            self._fh = fh

        def read(self, *a):
            data = self._fh.read(*a)
            widest.append(len(data))
            return data

        def readline(self, *a):
            data = self._fh.readline(*a)
            widest.append(len(data))
            return data

        def __iter__(self):
            for line in self._fh:
                widest.append(len(line))
                yield line

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return self._fh.__exit__(*a)

    monkeypatch.setattr(tp, "open", lambda *a, **k: _Spy(real_open(*a, **k)), raising=False)
    ev = tp.TranscriptPublisher().recover_from_file(str(f), now=NOW)
    assert [p["id"] for ns, p in ev] == ["toolu_A"]
    assert max(widest) < 100_000                  # one record at a time, not the 800 KB file


def test_replay_survives_a_record_of_unexpected_shape(tmp_path):
    f = tmp_path / "odd.jsonl"
    _write(f, [{"type": "assistant", "timestamp": T0, "message": "Task"},    # string `message`
               {"type": "user", "timestamp": T0, "message": ["Agent"]},
               dispatch(), ack()])
    ev = tp.TranscriptPublisher().recover_from_file(str(f), now=NOW)
    assert [p["id"] for ns, p in ev] == ["toolu_A"]


def test_recover_into_never_fails_run_whatever_the_replay_raises(monkeypatch, capsys):
    _quiet_source_bus(monkeypatch)
    pub = tp.TranscriptPublisher()
    monkeypatch.setattr(pub, "recover_from_file", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("synthetic")))
    relay = tp._Relay(_CaptureBus(), pub, "x", False)
    tp._recover_into(relay, "/nonexistent", 0)                # must not raise
    assert "restart replay skipped" in capsys.readouterr().err


def test_replay_does_not_publish_a_chip_older_than_the_heartbeat_cap(tmp_path):
    f = tmp_path / "old.jsonl"
    _write(f, [dispatch(), ack()])
    pub = tp.TranscriptPublisher()
    assert pub.recover_from_file(str(f), now=epoch0 + tp.HEARTBEAT_MAX_RUN_S + 60) == []
    assert pub._pending_subagents == {}
    inside = tp.TranscriptPublisher().recover_from_file(str(f), now=epoch0 + tp.HEARTBEAT_MAX_RUN_S - 60)
    assert [p["id"] for ns, p in inside] == ["toolu_A"]


# ---- QA finding 8: a replayed chip carries its elapsed time from the first publish --------------

def test_replayed_chip_carries_elapsed_seconds(tmp_path):
    f = tmp_path / "s.jsonl"
    _write(f, [dispatch(), ack()])
    ev = tp.TranscriptPublisher().recover_from_file(str(f), now=epoch0 + 1234.0)
    assert [p["el"] for ns, p in ev] == [1234.0]


# ---- QA round 2, finding 6: test gaps (no behaviour change) ------------------------------------

def test_replay_opens_a_chip_for_an_unfinished_dispatch_under_the_task_tool_name(tmp_path):
    """The `Task` name must reach the replay: with no result the chip is open, with a result it is not."""
    f = tmp_path / "t.jsonl"
    _write(f, [dispatch("toolu_T", "Synthetic task job", T0, name="Task")])
    ev = tp.TranscriptPublisher().recover_from_file(str(f), now=NOW)
    assert [(p["id"], p["status"], p["desc"]) for ns, p in ev] == [
        ("toolu_T", "dispatched", "Synthetic task job")]


def test_a_replayed_chip_carries_the_model_of_its_dispatch(tmp_path):
    f = tmp_path / "m.jsonl"
    _write(f, [dispatch(), ack()])
    ev = tp.TranscriptPublisher().recover_from_file(str(f), now=NOW)
    assert [p.get("model") for ns, p in ev] == ["opus"]


@pytest.mark.parametrize("carrier", ["queue-enqueue", "attachment-queued"])
def test_a_notification_after_leading_whitespace_still_closes_the_chip(carrier):
    """The begin rule skips leading whitespace: the harness may pad the queued text."""
    pub = opened(tp.TranscriptPublisher())
    assert [p["status"] for p in feed(pub, [CARRIERS[carrier]("\n  " + notif(), T1)])] == ["done"]


def test_recover_into_an_emit_failure_for_one_chip_drops_no_other(tmp_path, monkeypatch, capsys):
    f = tmp_path / "two.jsonl"
    _write(f, [dispatch("toolu_A", "Job A"), ack("toolu_A", "agentA0001"),
               dispatch("toolu_B", "Job B"), ack("toolu_B", "agentB0001")])
    _quiet_source_bus(monkeypatch)
    sent = []

    class _FlakyBus:
        def publish_state(self, ns, payload, source=None):
            if payload["id"] == "toolu_A":
                raise RuntimeError("synthetic publish failure")
            sent.append(payload["id"])

    relay = tp._Relay(_FlakyBus(), tp.TranscriptPublisher(), "x", False)
    tp._recover_into(relay, str(f), f.stat().st_size, now=NOW)     # must not raise
    err = capsys.readouterr().err
    assert sent == ["toolu_B"]
    assert len([ln for ln in err.splitlines() if "restart replay" in ln]) == 1
