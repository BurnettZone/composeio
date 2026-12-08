"""Held-queue send failures: what the acceptance file does not cover.

[CXC-SOB-HELD-QUEUE-SEND-FAILURES] with [CXC-SOB-HQ-R2-RETRY], [CXC-SOB-HQ-R4-TRANSIENT],
[CXC-SOB-HQ-R5-UNCHANGED] and [CXC-SOB-IF-QUEUE-LOCKING]. Same fixtures and seams as
test_transport_mqtt_send_failures.py (a fake client set as `transport._client`). Every wait for an
outcome has a deadline; a fixed sleep appears only where a test proves that nothing happens in a window.
"""

import logging
import threading
import time

import pytest

import composeio.transport_mqtt as transport_module
from composeio.transport_mqtt import MQTTTransport

from .held_queue_adapter import (
    DEADLINE_S,
    LIMIT,
    LOGGER_NAME,
    RecordingHandler,
    event,
    join_all,
    running,
    start_thread,
    topic_of,
    transport_log,
    try_call,
    wait_until,
)


def _new_threads(before):
    return [t for t in threading.enumerate() if t not in before and t.is_alive()]


def test_a_message_in_flight_is_never_shed_at_the_cap(monkeypatch):
    """[CXC-SOB-HQ-R5-UNCHANGED] (a) Wrong implementation: the cap sheds the front message while it is being
    published, so m1 (in flight, then failed) is lost and the wire is m2, m3. The client's publish sends two more
    messages from the same thread, which takes the queue past a cap of 2. Expected: the oldest message that is not
    in flight (m2) is shed and counted, and the wire is m1, m3."""
    monkeypatch.setattr(MQTTTransport, "PENDING_MAX", 2)
    dropped_during = []
    entered = []

    with running(limit=LIMIT, interval=0.05) as h:
        h.link_up()
        h.client.fail_once[topic_of("m1")] = [OSError("planted")]

        def hook(topic):
            if topic == topic_of("m1") and not entered:
                entered.append(topic)
                assert h.send(event("m2")) is None
                assert h.send(event("m3")) is None
                dropped_during.append(h.counter("pending_dropped"))

        h.client.hook = hook
        assert h.send(event("m1")) is None, "the first send raised"
        settled = wait_until(lambda: h.pending() == 0 and len(h.wire_topics()) == 2)
        assert settled, f"the queue did not drain: pending={h.pending()} wire={h.wire_topics()}"
        assert dropped_during == [1], f"pending_dropped was {dropped_during} after the cap was crossed once"
        expected = [topic_of("m1"), topic_of("m3")]
        assert h.wire_topics() == expected, f"wire was {h.wire_topics()}, expected {expected}"


def test_a_retry_never_runs_on_the_thread_that_ran_the_connect():
    """[CXC-SOB-HQ-R2-RETRY] Wrong implementation: the failed flush waits out the interval and retries on the thread
    that ran the connect callback (paho's network thread), which blocks that thread. Expected: the connect returns
    while m1 is still queued, and the second attempt is made on another thread."""
    attempt_threads = []
    with running(limit=LIMIT, interval=0.05) as h:
        assert h.send(event("m1")) is None, "queueing m1 with the link down raised"
        h.client.fail_once[topic_of("m1")] = [OSError("planted")]
        h.client.hook = lambda topic: attempt_threads.append(threading.current_thread())
        results = []
        paho = threading.Thread(target=lambda: results.append(h.connect()), name="simulated-paho-thread", daemon=True)
        paho.start()
        assert not join_all([paho]), "the connect did not return"
        assert results == [None], f"the connect raised: {results}"
        settled = wait_until(lambda: h.pending() == 0 and len(h.wire_topics()) == 1)
        assert settled, f"m1 was not retried to the wire: pending={h.pending()}"
        assert len(attempt_threads) == 2, f"m1 was attempted {len(attempt_threads)} times; expected 2"
        assert attempt_threads[0] is paho, "the first attempt was not made by the connect"
        assert attempt_threads[1] is not paho, "the retry ran on the thread that ran the connect"
        assert attempt_threads[1] is not threading.current_thread(), "the retry ran on the test thread"


def test_stop_while_a_retry_is_publishing_waits_for_it_and_ends_the_retry():
    """[CXC-SOB-HQ-R2-RETRY] Wrong implementation: stop() returns while the retry is inside a publish, so a thread of
    the retry is alive when stop() returns; or the retry goes on after the publish returns. Expected: stop() does not
    return while that publish is in progress, and does not deadlock; once it is released stop() returns, no thread
    started by the transport is alive, and no publish follows within 5 intervals."""
    before = set(threading.enumerate())
    entered = threading.Event()
    release = threading.Event()
    seen = []

    def hook(topic):
        seen.append(topic)
        if len(seen) == 2:      # the first attempt is the connect's, the second is the retry's
            entered.set()
            release.wait(DEADLINE_S)

    with running(limit=100, interval=0.05) as h:
        h.client.fail_always[topic_of("m1")] = OSError("planted")
        assert h.send(event("m1")) is None, "queueing m1 with the link down raised"
        h.client.hook = hook
        assert h.connect() is None, "the connect raised"
        assert wait_until(entered.is_set), "the retry never published"
        stop_results = []
        stopper = start_thread(lambda: stop_results.append(h.stop()))
        try:
            stopper.join(0.3)
            assert stopper.is_alive(), "stop() returned while the retry was still inside its publish"
        finally:
            release.set()
        assert not join_all([stopper]), "stop() did not return after the publish was released"
        assert stop_results == [None], f"stop() raised: {stop_results}"
        alive = _new_threads(before)
        assert not alive, f"threads started by the transport alive after stop(): {[t.name for t in alive]}"
        made = len(h.client.calls)
        time.sleep(5 * 0.05)  # the stated window: no publish within 5 intervals of stop()
        assert len(h.client.calls) == made, f"{len(h.client.calls) - made} publish(es) after stop()"


def test_stop_does_not_wait_out_the_retry_interval():
    """[CXC-SOB-HQ-R2-RETRY] Wrong implementation: the retry thread sleeps the whole interval and stop() waits for it
    (or gives up after a timeout and leaves the thread running). Expected: with an interval of 30 s and the retry
    waiting for it, stop() returns within 3 s and no thread started by the transport is alive."""
    before = set(threading.enumerate())
    with running(limit=LIMIT, interval=30.0) as h:
        h.client.fail_always[topic_of("m1")] = OSError("planted")
        assert h.send(event("m1")) is None, "queueing m1 with the link down raised"
        assert h.connect() is None, "the connect raised"
        assert h.pending() == 1, f"expected m1 waiting for its retry, pending={h.pending()}"
        assert _new_threads(before), "no retry thread was waiting for the interval"
        time.sleep(0.2)  # the stated window: the retry thread gets to its wait, not just to its first check
        began = time.monotonic()
        assert h.stop() is None, "stop() raised"
        took = time.monotonic() - began
        assert took < 3.0, f"stop() took {took:.1f} s with a retry waiting out an interval of 30 s"
        alive = _new_threads(before)
        assert not alive, f"threads started by the transport alive after stop(): {[t.name for t in alive]}"


def test_stop_called_from_the_retry_threads_own_log_handler_does_not_deadlock():
    """[CXC-SOB-HQ-R2-RETRY] with [CXC-SOB-IF-QUEUE-LOCKING] Wrong implementation: stop() joins the retry thread from
    that thread (an error or a deadlock), or is called with the queue lock held. Expected: a handler on the retry
    thread that calls stop() on the drop WARNING gets a return with no exception, and the retry thread then ends."""
    before = set(threading.enumerate())
    test_thread = threading.current_thread()
    outcome = []
    done = threading.Event()

    def on_record(record):
        if record.levelno == logging.WARNING and threading.current_thread() is not test_thread and not done.is_set():
            outcome.append(try_call(h.transport.stop)[1])
            done.set()

    with running(limit=2, interval=0.05) as h:
        h.client.fail_always[topic_of("m1")] = OSError("planted")
        assert h.send(event("m1")) is None, "queueing m1 with the link down raised"
        with transport_log(RecordingHandler(callback=on_record)):
            assert h.connect() is None, "the connect raised"
            assert done.wait(DEADLINE_S), "the retry thread never logged the drop"
        assert outcome == [None], f"stop() called from the retry thread's handler raised: {outcome}"
        assert wait_until(lambda: not _new_threads(before)), (
            f"the retry thread did not end: {[t.name for t in _new_threads(before)]}"
        )
        assert h.counter("send_dropped_transient") == 1, "the drop was not counted"


def test_a_transport_that_was_stopped_and_started_again_retries_again():
    """[CXC-SOB-HQ-R2-RETRY] Wrong implementation: the stop is permanent, so after start() a failed message is never
    retried (pending stays 1). Expected: after stop() nothing is attempted; after start() a message that fails once
    with the link up reaches the wire at the retry."""
    topic = topic_of("m1")
    with running(limit=LIMIT, interval=0.05) as h:
        h.transport.stop()
        h.link_up()
        h.client.fail_once[topic] = [OSError("planted")]
        assert h.send(event("m1")) is None, "sending m1 after stop() raised"
        time.sleep(5 * 0.05)  # the stated window: no attempt within 5 intervals of a send after stop()
        assert len(h.calls_for(topic)) == 1, f"m1 was retried after stop(): {len(h.calls_for(topic))} attempts"
        h.transport.start()
        settled = wait_until(lambda: h.pending() == 0 and len(h.wire_for(topic)) == 1)
        assert settled, f"m1 was not retried after start(): pending={h.pending()} calls={len(h.calls_for(topic))}"


def test_repeats_of_a_failed_attempt_log_nothing_above_debug():
    """[CXC-SOB-HQ-R4-TRANSIENT] Wrong implementation: every failed attempt logs a WARNING. With a limit of 5 the
    message fails 5 times. Expected: exactly two records at INFO or above name it, both WARNINGs (the first failure and
    the drop), and the three repeats are logged at DEBUG."""
    topic = topic_of("m1")
    logger = logging.getLogger(LOGGER_NAME)
    old_level = logger.level
    logger.setLevel(logging.DEBUG)
    try:
        with running(limit=5, interval=0.02) as h, transport_log() as cap:
            h.client.fail_always[topic] = OSError("planted")
            assert h.send(event("m1")) is None, "queueing m1 with the link down raised"
            assert h.connect() is None, "the connect raised"
            settled = wait_until(lambda: h.counter("send_dropped_transient") == 1)
            assert settled, f"m1 was not dropped: transient={h.counter('send_dropped_transient')}"
            wait_until(lambda: len([r for r in cap.records if r.levelno == logging.WARNING and topic in r.getMessage()]) >= 2)
            named = [r for r in cap.records if topic in r.getMessage()]
            loud = [r for r in named if r.levelno >= logging.INFO]
            assert [r.levelno for r in loud] == [logging.WARNING, logging.WARNING], (
                f"expected two WARNINGs naming m1, got {[(r.levelname, r.getMessage()) for r in loud]}"
            )
            quiet = [r for r in named if r.levelno == logging.DEBUG]
            assert len(quiet) == 3, f"expected 3 DEBUG records for the repeats, got {len(quiet)}"
            assert len(h.calls_for(topic)) == 5, f"m1 was published {len(h.calls_for(topic))} times; expected 5"
    finally:
        logger.setLevel(old_level)


def test_no_retry_thread_runs_unless_there_is_something_to_retry():
    """[CXC-SOB-HQ-R2-RETRY] Wrong implementation: a retry thread is started with nothing to retry, or is left running
    after the queue is empty (a thread leaked by every transport that is never stopped). Expected: no new thread
    while a message is held with the link down, none after a flush that succeeds, one while a failed message waits,
    and none again once it has been sent."""
    before = set(threading.enumerate())
    with running(limit=LIMIT, interval=0.05) as h:
        assert h.send(event("m1")) is None, "queueing m1 with the link down raised"
        assert not _new_threads(before), "a thread was started for a message held with the link down"
        assert h.connect() is None, "the connect raised"
        assert h.pending() == 0, f"the flush did not send m1: pending={h.pending()}"
        assert not _new_threads(before), "a thread was left running after a flush that succeeded"
        blocked = threading.Event()
        release = threading.Event()

        def hold_first_retry(topic):
            if topic == topic_of("m2") and len(h.calls_for(topic_of("m2"))) == 1:
                blocked.set()
                release.wait(DEADLINE_S)

        h.client.fail_once[topic_of("m2")] = [OSError("planted")]
        h.client.hook = hold_first_retry
        assert h.send(event("m2")) is None, "sending m2 raised"
        assert wait_until(blocked.is_set), "the retry never attempted m2"
        assert _new_threads(before), "no thread was running while a failed message waited for its retry"
        release.set()
        settled = wait_until(lambda: h.pending() == 0 and len(h.wire_for(topic_of("m2"))) == 1)
        assert settled, f"m2 did not reach the wire: pending={h.pending()}"
        assert wait_until(lambda: not _new_threads(before)), (
            f"a retry thread was left running with the queue empty: {[t.name for t in _new_threads(before)]}"
        )


def test_health_does_not_take_the_queue_lock():
    """[CXC-SOB-IF-QUEUE-LOCKING] (5) Wrong implementation: health() takes the queue lock, so a health check waits
    for a publish in progress and for the connect callback. Expected: while another thread holds the lock, health()
    returns within the deadline and reads pending."""
    with running() as h:
        assert h.send(event("m1")) is None, "queueing m1 with the link down raised"
        holding = threading.Event()
        release = threading.Event()

        def hold_the_lock():
            with h.transport._pending_lock:
                holding.set()
                release.wait(DEADLINE_S)

        holder = start_thread(hold_the_lock)
        try:
            assert holding.wait(DEADLINE_S), "the lock was never taken"
            reads = []
            reader = start_thread(lambda: reads.append(h.pending()))
            assert not join_all([reader], timeout=1.0), "health() did not return while another thread held the lock"
            assert reads == [1], f"health() read pending {reads}"
        finally:
            release.set()
        assert not join_all([holder]), "the lock holder did not finish"


# ---------------------------------------------------------------------------------------------------------------
# The retry thread's start and stop, and the guards of the retry loop.
# ---------------------------------------------------------------------------------------------------------------
RETRY_THREAD = "mqtt-held-retry"
_BEFORE: set = set()


@pytest.fixture(autouse=True)
def _snapshot_threads():
    _BEFORE.clear()
    _BEFORE.update(threading.enumerate())


def _retry_threads():
    """The live retry threads this test started (conftest reports one that another test leaked, at that test)."""
    return [t for t in threading.enumerate() if t.name == RETRY_THREAD and t.is_alive() and t not in _BEFORE]


def _patch_thread_start(monkeypatch, behaviour):
    """Wrap Thread.start for the retry thread only: `behaviour(real_start, thread)` decides what happens."""
    real = threading.Thread.start

    def start(self):
        if self.name == RETRY_THREAD:
            return behaviour(real, self)
        return real(self)

    monkeypatch.setattr(threading.Thread, "start", start)


def _warnings_with(cap, text):
    return [r for r in cap.records if r.levelno == logging.WARNING and text in r.getMessage()]


def test_stop_between_registering_and_starting_the_retry_thread_does_not_raise(monkeypatch):
    """[CXC-SOB-HQ-R2-RETRY] / [CXC-SOB-NETWORK-LOOP-SURVIVES] Wrong implementation: the thread is registered before it
    is started, so stop() in that window joins a thread that has not started and raises, before the network loop is
    stopped. Expected: stop() returns None, the link is down after it, and no retry thread is left."""
    in_window = threading.Event()
    go = threading.Event()

    def behaviour(real, thread):
        in_window.set()
        go.wait(DEADLINE_S)
        return real(thread)

    _patch_thread_start(monkeypatch, behaviour)
    with running(limit=100, interval=30.0) as h:
        h.link_up()
        h.client.fail_always[topic_of("m1")] = OSError("planted")
        sender = start_thread(lambda: h.send(event("m1")))
        assert in_window.wait(DEADLINE_S), "the retry thread was never started"
        results = []
        stopper = start_thread(lambda: results.append(h.stop()))
        try:
            stopper.join(0.3)   # the stated window: stop() either fails at once or waits for the start
        finally:
            go.set()
        assert not join_all([stopper, sender]), "stop() or send() did not return"
        assert results == [None], f"stop() raised: {results}"
        assert h.transport._connected is False, "stop() returned with the link still up"
        assert wait_until(lambda: not _retry_threads()), "a retry thread was left running after stop()"


def test_no_retry_thread_starts_after_stop_has_set_its_flag(monkeypatch):
    """[CXC-SOB-HQ-R2-RETRY] Wrong implementation: the stop flag is checked before the registration but not under the
    lock that registers, so a thread starts after stop() has set the flag. The test holds that lock, sets the flag as
    stop() does, and lets a failed send go on. Expected: no thread is started and none is registered."""
    started = []
    _patch_thread_start(monkeypatch, lambda real, thread: started.append(thread) or real(thread))
    with running(limit=100, interval=30.0) as h:
        h.link_up()
        h.client.fail_always[topic_of("m1")] = OSError("planted")
        ctl = h.transport._retry_ctl
        ctl.acquire()
        try:
            sender = start_thread(lambda: h.send(event("m1")))
            time.sleep(0.2)     # the stated window: the sender is at the registration, waiting for the lock
            h.transport._stopped = True
        finally:
            ctl.release()
        assert not join_all([sender]), "send() did not return"
        assert started == [], "a retry thread was started after the stop flag was set"
        assert h.transport._retry_threads == {}, "a thread was registered after the stop flag was set"
        assert h.transport._retry_active is None


def test_a_retry_thread_that_cannot_start_is_not_raised_from_send(monkeypatch):
    """[CXC-SOB-IF-SEND-ERROR-MODEL] Wrong implementation: send() raises when the thread cannot start (the message is
    queued, so a caller that sends again puts it on the wire twice), and the failed thread stays recorded as the
    running retry. Expected: send() returns None, nothing records a retry as running, ONE WARNING says it could not
    start, and the next send starts one that drains the queue in order."""
    failing = [True]

    def behaviour(real, thread):
        if failing[0]:
            raise RuntimeError("can't start new thread")
        return real(thread)

    _patch_thread_start(monkeypatch, behaviour)
    with running(limit=LIMIT, interval=0.05) as h, transport_log() as cap:
        h.link_up()
        h.client.fail_once[topic_of("m1")] = [OSError("planted")]
        assert h.send(event("m1")) is None, "send() raised although the message is queued"
        assert h.pending() == 1
        assert h.transport._retry_active is None, "a retry is recorded as running"
        assert h.transport._retry_threads == {}, "the thread that did not start is registered"
        assert len(_warnings_with(cap, "could not start")) == 1, [r.getMessage() for r in cap.records]
        failing[0] = False
        assert h.send(event("m2")) is None
        assert wait_until(lambda: h.pending() == 0), f"the queue did not drain: pending={h.pending()}"
        assert h.wire_topics() == [topic_of("m1"), topic_of("m2")]
        assert len(_warnings_with(cap, "could not start")) == 1


def test_a_retry_thread_that_cannot_start_is_not_raised_from_the_connect_callback(monkeypatch):
    """[CXC-SOB-HQ-R5-UNCHANGED] (e) Wrong implementation: the connect callback ends with the start error, so the
    flush that failed is never retried. Expected: the connect returns None, ONE WARNING says the retry could not
    start, nothing records a retry as running, and the next connect delivers the message."""
    failing = [True]

    def behaviour(real, thread):
        if failing[0]:
            raise RuntimeError("can't start new thread")
        return real(thread)

    _patch_thread_start(monkeypatch, behaviour)
    with running(limit=LIMIT, interval=0.05) as h, transport_log() as cap:
        assert h.send(event("m1")) is None, "queueing m1 with the link down raised"
        h.client.fail_once[topic_of("m1")] = [OSError("planted")]
        assert h.connect() is None, "the connect callback raised"
        assert h.pending() == 1
        assert h.transport._retry_active is None, "a retry is recorded as running"
        assert len(_warnings_with(cap, "could not start")) == 1, [r.getMessage() for r in cap.records]
        failing[0] = False
        assert h.connect() is None
        assert wait_until(lambda: h.pending() == 0 and len(h.wire_topics()) == 1), (
            f"m1 was not delivered: pending={h.pending()}")


def _block_second_publish(h, seen, entered, release):
    """The first publish fails (the connect's attempt); the second (the retry's) blocks until released."""
    def hook(topic):
        seen.append(topic)
        if len(seen) == 1:
            raise OSError("planted")
        if len(seen) == 2:
            entered.set()
            release.wait(DEADLINE_S)

    h.client.hook = hook


def test_after_a_stop_that_timed_out_the_retry_publishes_no_more_than_the_one_in_flight():
    """[CXC-SOB-HQ-R2-RETRY] Wrong implementation: the drain does not look for the stop between messages, so a retry
    that was blocked in a publish when stop() timed out goes on publishing the whole queue. Expected: the message in
    flight is the last one published after stop() returns, and the other four stay queued and pending."""
    seen, entered, release = [], threading.Event(), threading.Event()
    with running(limit=100, interval=0.05) as h:
        h.transport.STOP_JOIN_TIMEOUT_S = 0.2
        for i in range(5):
            assert h.send(event(f"m{i}")) is None
        _block_second_publish(h, seen, entered, release)
        assert h.connect() is None
        assert entered.wait(DEADLINE_S), "the retry never published"
        try:
            assert h.stop() is None
            at_stop = len(seen)
        finally:
            release.set()
        assert wait_until(lambda: not _retry_threads()), "the retry thread did not end"
        # `seen` counts a publish as it begins, so the one in flight is already in `at_stop`.
        assert len(seen) == at_stop, f"{len(seen) - at_stop} publishes began after stop() returned; expected none"
        assert h.pending() == 4, f"pending={h.pending()}; the four messages not sent must stay queued"


def test_an_old_retry_thread_does_not_survive_a_stop_and_a_start():
    """[CXC-SOB-HQ-R2-RETRY] Wrong implementation: the thread looks only at the transport's stop flag, which start()
    clears, so a thread whose stop timed out goes on after the restart. The test holds the queue lock so that stop()
    and start() both run before the waiting thread can look again. Expected: the old thread ends and the new run
    starts its own thread when something is sent."""
    with running(limit=100, interval=30.0) as h:
        h.transport.STOP_JOIN_TIMEOUT_S = 0.2
        h.link_up()
        h.client.fail_always[topic_of("m1")] = OSError("planted")
        assert h.send(event("m1")) is None
        assert wait_until(lambda: len(_retry_threads()) == 1)
        old = _retry_threads()[0]
        time.sleep(0.2)     # the stated window: the thread is in its wait, not before it
        with h.transport._pending_lock:
            assert h.stop() is None     # sets the thread's event; the join times out, the thread waits for the lock
            h.transport.start()         # clears the stop flag
            h.link_up()                 # stop() took the link down; the old thread must end for the stop, not for that
        assert not join_all([old], timeout=2.0), "the old retry thread survived the stop and the start"
        assert h.pending() == 1
        assert len(h.calls_for(topic_of("m1"))) == 1, "the old thread made a further attempt after the restart"


def test_a_send_on_a_link_whose_network_loop_is_dead_is_queued_not_published(monkeypatch):
    """[CXC-SOB-NETWORK-LOOP-SURVIVES] Wrong implementation: the link-up signal is the flag alone, so a send publishes
    through a client whose loop is dead. Expected: with the flag up and the loop reported dead nothing is published,
    the message is queued, and no retry thread is started."""
    monkeypatch.setattr(transport_module, "network_loop_state", lambda client: (False, 1))
    with running(limit=LIMIT, interval=0.05) as h:
        h.link_up()
        assert h.send(event("m1")) is None
        assert h.client.calls == [], f"published on a dead loop: {h.call_topics()}"
        assert h.pending() == 1
        assert not _retry_threads()


def test_twenty_failed_sends_run_one_retry_thread():
    """[CXC-SOB-HQ-R2-RETRY] Wrong implementation: each queued send starts its own retry thread. Expected: one failed
    message at the front and 19 more sends behind it leave exactly one retry thread."""
    with running(limit=100, interval=30.0) as h:
        h.link_up()
        h.client.fail_always[topic_of("m0")] = OSError("planted")
        for i in range(20):
            assert h.send(event(f"m{i}")) is None
        assert len(_retry_threads()) == 1, f"{len(_retry_threads())} retry threads for 20 sends"
        assert len(h.transport._retry_threads) == 1


def test_a_send_queued_behind_a_held_message_starts_the_retry():
    """[CXC-SOB-HQ-R2-RETRY] Wrong implementation: only a failed first attempt starts the retry; a send that joins a
    non-empty queue with the link up does not. Expected: m1 is held while the link is down, the flag goes up without a
    connect, and a send of m2 starts the retry, which delivers m1 then m2."""
    with running(limit=LIMIT, interval=0.05) as h:
        assert h.send(event("m1")) is None
        h.link_up()
        assert h.send(event("m2")) is None
        assert wait_until(lambda: h.pending() == 0), f"the queue was never drained: pending={h.pending()}"
        assert h.wire_topics() == [topic_of("m1"), topic_of("m2")]


def test_the_retry_makes_no_attempt_while_the_link_is_down():
    """[CXC-SOB-HQ-R2-RETRY] Wrong implementation: the loop does not look at the link, so a thread waiting for its
    interval retries through a link that went down. Expected: one attempt, the link goes down, no further attempt, and
    the thread ends."""
    with running(limit=100, interval=0.1) as h:
        h.link_up()
        h.client.fail_always[topic_of("m1")] = OSError("planted")
        assert h.send(event("m1")) is None
        h.link_down()
        assert wait_until(lambda: not _retry_threads()), "the retry thread did not end with the link down"
        time.sleep(0.4)     # the stated window: four intervals with the link down
        assert len(h.calls_for(topic_of("m1"))) == 1, f"{len(h.calls_for(topic_of('m1')))} attempts with the link down"
        assert h.pending() == 1


def test_the_retry_thread_leaves_the_registry_when_it_ends():
    """[CXC-SOB-HQ-R2-RETRY] Wrong implementation: a finished retry thread stays in the registry. Expected: after a
    failed message has been delivered, the registry is empty and no retry is recorded as running."""
    with running(limit=LIMIT, interval=0.02) as h:
        h.link_up()
        for i in range(10):
            h.client.fail_once[topic_of(f"m{i}")] = [OSError("planted")]
            assert h.send(event(f"m{i}")) is None
            assert wait_until(lambda: h.pending() == 0)
        assert wait_until(lambda: h.transport._retry_threads == {}), (
            f"{len(h.transport._retry_threads)} finished threads still registered")
        assert h.transport._retry_active is None


def _shed_setup(monkeypatch, h):
    """Link up, no retry thread (the drains are made by hand), a cap of 2. m1 fails once, then m2 and m3 shed it."""
    monkeypatch.setattr(MQTTTransport, "PENDING_MAX", 2)
    monkeypatch.setattr(MQTTTransport, "_ensure_retry", lambda self: None)
    h.link_up()


def _drain_now(h):
    with h.transport._pending_lock:
        h.transport._next_attempt_at = 0
        h.transport._drain()


def test_a_shed_front_message_takes_its_attempt_count_and_its_warned_flag_with_it(monkeypatch):
    """[CXC-SOB-HQ-R4-TRANSIENT] Wrong implementation: when the cap sheds the front message, the next one inherits its
    attempt count and its warned flag. With a limit of 3: m1 fails once (1 attempt, warned), m2 and m3 shed it. Expected:
    m2's first failure gets its own WARNING (two in all) and m2 has the full 3 attempts."""
    with running(limit=3, interval=0.05) as h, transport_log() as cap:
        _shed_setup(monkeypatch, h)
        h.client.fail_always[topic_of("m1")] = OSError("planted")
        h.client.fail_always[topic_of("m2")] = OSError("planted")
        assert h.send(event("m1")) is None
        assert h.send(event("m2")) is None
        assert h.send(event("m3")) is None
        assert h.counter("pending_dropped") == 1
        _drain_now(h)
        assert len(_warnings_with(cap, "stays at the front")) == 2, [r.getMessage() for r in cap.records]
        for _ in range(5):
            _drain_now(h)
            if h.counter("send_dropped_transient"):
                break
        assert len(h.calls_for(topic_of("m2"))) == 3, f"m2 had {len(h.calls_for(topic_of('m2')))} attempts; expected 3"


def test_the_warned_flag_is_cleared_when_the_front_message_leaves(monkeypatch):
    """[CXC-SOB-HQ-R4-TRANSIENT] Wrong implementation: the flag that says a first-failure WARNING was written stays set
    when the front message is sent, so the next message's first failure is only logged at DEBUG. Expected: m1 fails
    once and is then sent; m2 fails once: two first-failure WARNINGs."""
    with running(limit=LIMIT, interval=0.05) as h, transport_log() as cap:
        monkeypatch.setattr(MQTTTransport, "_ensure_retry", lambda self: None)
        h.link_up()
        h.client.fail_once[topic_of("m1")] = [OSError("planted")]
        assert h.send(event("m1")) is None
        _drain_now(h)
        assert h.pending() == 0 and h.wire_topics() == [topic_of("m1")]
        h.client.fail_once[topic_of("m2")] = [OSError("planted")]
        assert h.send(event("m2")) is None
        assert len(_warnings_with(cap, "stays at the front")) == 2, [r.getMessage() for r in cap.records]


def test_one_exception_in_a_retry_pass_does_not_end_the_retry():
    """[CXC-SOB-TICK-SURVIVES] The held-queue retry publishes to the bus, so one Exception in a pass is logged and
    the next pass runs. Wrong implementation: one try around the whole loop ends the retry thread, and the message
    stays held until another send or a connect starts a new one. Expected: the first retry pass raises, the next
    delivers m1, and the queue drains."""
    with running(limit=100, interval=0.05) as h:
        h.link_up()
        h.client.fail_once[topic_of("m1")] = [OSError("planted")]
        real_drain = h.transport._drain
        passes = []

        def flaky_drain(*args, **kwargs):
            if kwargs.get("retry"):
                passes.append(1)
                if len(passes) == 1:
                    raise RuntimeError("planted: one bad retry pass")
            return real_drain(*args, **kwargs)

        h.transport._drain = flaky_drain
        assert h.send(event("m1")) is None
        assert wait_until(lambda: h.pending() == 0), (
            f"the retry ended after one bad pass: pending={h.pending()}, retry passes={len(passes)}")
        assert topic_of("m1") in h.wire_topics()
        assert len(passes) >= 2
