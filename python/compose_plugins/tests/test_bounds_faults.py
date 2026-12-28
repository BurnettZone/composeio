"""The instrument has to be able to fail. Each cap and clamp that the package promises (the
limits of a text of a frame, of a frame, of a notice, of a Collector's maps, of the inbox, of the
marks and tickets, of the queue of a plug-in, of what is read of a child's error output; the
clamps of a sender's numbers; the forgetting of a silent emitter) is taken out here, one at a
time, in the running process, and ``test_bounds_fuzz.py`` must go red: one of the entries named
for the fault, or another that is run after it. A fault that no entry sees is a limit that the
instrument does not guard, and fails its own test.

The faults are 15 planted limits (marks per name, inbox per name and in all,
the clamps of ``after_s``, ``validity_s`` and ``total``, digests a step, tickets, the quiet name,
audiences, the status, the notice, the frame, the last words, the queue bytes), and one for each
further limit listed after them in FAULTS. The control is the same entries without a fault, in
``test_bounds_fuzz.py`` itself."""
from __future__ import annotations

import inspect
import textwrap
from dataclasses import replace

import pytest

from compose_plugins import runner as R, weight as W
from compose_plugins.peers import Collector, collector as C, frame as F, store as S

import test_bounds_fuzz as FZ
import test_phost_bounds as PB
import test_weight as TW
from phost_helpers import bench, raw_line  # noqa: F401 - a fixture
from test_bounds_fuzz import quiet_logs, work  # noqa: F401 - fixtures

HUGE = 10 ** 12


# --------------------------------------------------------------------------- #
# The entries: what the instrument runs, each of which stops at its first red
# --------------------------------------------------------------------------- #
def fuzz1():
    FZ.drive(1, 64, 120)


def fuzz3():
    FZ.drive(3, 17, 120, limit=50)


def fuzz4():
    FZ.drive(4, 1, 120)


def peaks(work, bench):
    FZ.test_each_hear_and_step_peaks_low_with_the_largest_fields_of_every_kind(work)


def squat(work, bench):
    FZ.test_the_squat_of_emitters_that_hold_an_item_and_fall_silent_ends()


def three(work, bench):
    FZ.test_the_reviewers_three_senders_stay_within_their_bounds()


def last_words(work, bench):
    FZ.test_the_error_output_read_at_the_end_of_a_child_is_cut()


def queue(work, bench):
    FZ.test_random_traffic_into_a_writer_that_reads_slowly()


def defaults(work, bench):
    FZ.test_the_limits_it_holds_the_code_to_are_the_defaults()


def marks(work, bench):
    FZ.test_marks_in_all_reach_their_limit_and_stay_there()


def host(work, bench, **plugin):
    FZ.host_run(bench, **plugin)


def weight(work, bench):
    FZ.weight_run(bench)


def unit_weight(work, bench):
    """The unit tests of the weight (test_weight.py), called here one by one."""
    for shape in TW.SHAPES:
        TW.test_the_weight_is_never_below_what_the_parse_holds(shape)
    TW.test_the_weight_is_never_below_what_the_parse_holds_for_random_short_texts_and_dicts()
    TW.test_the_bound_of_the_bus_log_is_true_for_the_shapes_that_were_over_it()
    TW.test_the_weight_of_a_text_is_the_worst_storage_of_its_kind()
    TW.test_the_three_shapes_of_the_review_are_far_over_the_budget_and_refused_unparsed_or_after()
    TW.test_a_value_at_the_budget_passes_and_a_little_over_it_does_not()
    TW.test_the_unparsed_count_is_a_lower_bound_of_the_weight_so_it_never_refuses_a_right_line()
    TW.test_the_budget_is_the_one_in_the_handoff()
    TW.test_the_count_counts_each_of_the_four_bytes_and_each_is_needed_to_refuse_a_line()
    TW.test_a_run_of_more_than_32_digits_is_refused_before_the_parse_and_32_are_not()
    TW.test_a_run_of_digits_is_found_wherever_it_lies_in_a_line_even_across_a_chunk()
    TW.test_integers_of_4300_digits_in_a_line_of_16_mib_are_refused_by_the_scan_alone()


def unit_weight_keys(work, bench):
    """Texts and numbers do not make a dict's keys count: the keys of a dict are weighed."""
    TW.test_dict_keys_are_weighed_whatever_else_in_the_dict_is_small()


def digits_runner(work, bench):
    """A line of integers of 4,300 digits is refused at the prescan, before a parse (the host's
    own handling of a line; test_phost_bounds.py)."""
    plugin = PB.bare_plugin()
    line = b'{"ns": "x", "type": "state", "val": [' + b",".join([b"9" * 4300] * 40) + b"]}\n"
    plugin._handle_line(line)
    assert plugin.heavy == {"prescan": 1, "exact": 0}, ("a line of big integers was parsed", plugin.heavy)


def event_weight(work, bench):
    """An EVENT over the budget is refused as a STATE is (test_phost_bounds.py)."""
    plugin = bench.running()
    bench.do(raw=[raw_line("plugins/printer/pong", "EVENT", {"pad": "y" * (300 * 1024)}),
                  raw_line("plugins/printer/pong", "EVENT", {"v": [[]] * 700})])
    assert plugin.counts()["publishes_refused"] == 2 and plugin.heavy == {"prescan": 0, "exact": 2}, (
        "an event over the budget was taken", plugin.heavy)


def name_cut(work, bench):
    """A refused name of 60,000 characters is kept and logged cut to 200 (test_phost_bounds.py)."""
    plugin = bench.running()
    bench.do(raw=[raw_line("x/" + "n" * 59_990 + str(i), "EVENT", {"a": 1}) for i in range(3)])
    assert plugin.heavy == {"prescan": 0, "exact": 0}, "the weight refused them, not the cut"
    assert len(plugin.refused_frames) == 3
    assert all(len(one) == 200 + len(":EVENT") for one in plugin.refused_frames), (
        "a refused name was kept whole", [len(one) for one in plugin.refused_frames])


ENTRIES = {"fuzz1": lambda w, b: fuzz1(), "fuzz3": lambda w, b: fuzz3(),
           "fuzz4": lambda w, b: fuzz4(), "peaks": peaks, "squat": squat, "three": three,
           "last_words": last_words, "queue": queue, "host": host, "defaults": defaults,
           "marks": marks, "weight": weight, "unit_weight": unit_weight,
           "unit_weight_keys": unit_weight_keys, "digits_runner": digits_runner, "event_weight": event_weight,
           "name_cut": name_cut}


# --------------------------------------------------------------------------- #
# The faults: (label, how it is planted, the entries that are to see it)
# --------------------------------------------------------------------------- #
def constant(module, name, value):
    return lambda mp: mp.setattr(module, name, value)


def undone(name: str):
    """A clamp taken out: ``_clamp_frame`` as it is, then *name* of the frame as it came."""
    def plant(mp):
        real = F._clamp_frame

        def faulty(frame):
            out = real(frame)
            if name == "after_s":
                return replace(out, items=frame.items)
            return replace(out, **{name: getattr(frame, name)})
        mp.setattr(F, "_clamp_frame", faulty)
    return plant


def door(table: str, field: str):
    return lambda mp: mp.setitem(getattr(F, table), field, HUGE)


def bytes_off(mp):
    real = R._Writer.put

    def put(self, state, line):
        self.byte_limit = HUGE
        return real(self, state, line)
    mp.setattr(R._Writer, "put", put)


def old_hear(mp):
    """A bad frame is kept, keyed by what the sender wrote."""
    def hear(self, message):
        name, value = message.namespace, message.value
        listed = any(C._listed(entry, name) for entry in self.accepts)
        if not listed or message.type is not C.MessageType.STATE:
            return
        instance = value.get("instance") if isinstance(value, dict) else None
        key = name, instance if isinstance(instance, str) else None
        read = C._read(name, value)
        with self._inbox_lock:
            if name not in self._held and name not in self._new:
                self._new.add(name)
            self._keep(key, read)
    mp.setattr(Collector, "_hear", hear)


def never(name: str):
    """A check of the weight of a message that refuses nothing: ``name`` of the runner."""
    return lambda mp: mp.setattr(R, name, lambda *args, **kwargs: False)


def at_the_line(owner, name: str, old: str, new: str):
    """A fault planted at one line of the code: the source of ``owner.name`` with *old* (it has to
    be there once, or this is a failure) replaced by *new*, run in the module's own names."""
    def plant(mp):
        func = getattr(owner, name)
        source = textwrap.dedent(inspect.getsource(func))
        assert source.count(old) == 1, f"{name}: the line to plant a fault in is not there once: {old!r}"
        space: dict = {}
        exec(compile(source.replace(old, new), f"<fault in {name}>", "exec"), func.__globals__, space)
        mp.setattr(owner, name, space[name])
    return plant


def both(label: str, plant, unit: str = "unit_weight"):
    """A fault that the unit tests and the instrument must each see by themselves."""
    return [(f"{label} (unit)", plant, [unit]), (f"{label} (instrument)", plant, ["weight"])]


KEYS = ("left.extend(one)\n                left.extend(one.values())",
        "left.extend(one.values())")
ASCII_LEN = ("size += TEXT + len(one) if one.isascii() else TEXT_WIDE + WIDE * len(one)",
             "size += TEXT if one.isascii() else TEXT_WIDE + WIDE * len(one)")
WIDE_LEN = ("size += TEXT + len(one) if one.isascii() else TEXT_WIDE + WIDE * len(one)",
            "size += TEXT + len(one) if one.isascii() else TEXT_WIDE")

FAULTS = [
    # the 15 planted limits
    ("marks-per-name", constant(S, "MARKS_PER_NAME", 20_000), ["fuzz4"]),
    ("inbox-per-name", constant(C, "INBOX_PER_NAME", 400), ["fuzz1", "peaks"]),
    ("after_s-clamp", undone("after_s"), ["fuzz1"]),
    ("validity-clamp", undone("validity_s"), ["fuzz1"]),
    ("digests-per-step", constant(C, "DIGESTS_PER_STEP", 10 ** 5), ["fuzz4", "fuzz1"]),
    ("tickets-per-audience", constant(C, "TICKETS_PER_AUDIENCE", 800), ["fuzz4"]),
    ("quiet-name", constant(C, "QUIET_NAME_S", 1e15), ["fuzz1"]),
    ("audiences-limit", None, ["host"]),
    ("total-clamp", undone("total"), ["fuzz1"]),
    ("status-shown", constant(R, "STATUS_SHOWN", HUGE), ["host"]),
    ("inbox-in-all", constant(C, "INBOX_PER_NAMES_LIMIT", HUGE), ["fuzz3"]),
    ("notice-cap", constant(R, "NOTICE_MAX", 256 * 1024 * 1024), ["host"]),
    # the budget of a message, in decoded weight: each point that enforces it, and its units
    ("weight-prescan", never("too_heavy_unparsed"), ["weight"]),
    ("weight-exact", never("is_too_heavy"), ["weight"]),
    ("weight-container", constant(W, "CONTAINER", 1), ["weight"]),
    ("weight-number", constant(W, "NUMBER", 1), ["weight"]),
    ("weight-text", constant(W, "TEXT", 1), ["weight"]),
    # faults that no test saw before these entries: each of them stayed green
    *both("weight-dict-keys-not-walked", at_the_line(W, "weight", *KEYS), "unit_weight_keys"),
    # three prices that the instrument cannot see by behaviour, and say so: ENTRY and DICT_EXTRA
    # are covered by the prices of the keys and values that go with them (held / weight stays under
    # 1.0 without them, which is what an upper bound with a margin is), and an int has at most 32
    # digits here (4 limbs: 16 bytes of the 48 of a number), so its term cannot take a message
    # over. They are seen by the unit tests: the prices pinned, and 4,000-digit ints weighed.
    ("weight-entry (unit)", constant(W, "ENTRY", 0), ["unit_weight"]),
    ("weight-dict-extra (unit)", constant(W, "DICT_EXTRA", 0), ["unit_weight"]),
    ("weight-int-term (unit)", at_the_line(W, "weight", "4 * (one.bit_length() // 30 + 1)", "0"),
     ["unit_weight"]),
    *both("weight-wide-character", constant(W, "WIDE", 1)),
    *both("weight-wide-text-length", at_the_line(W, "weight", *WIDE_LEN)),
    *both("weight-ascii-text-length", at_the_line(W, "weight", *ASCII_LEN)),
    *both("weight-wide-header", constant(W, "TEXT_WIDE", 1)),
    ("exact-check-of-events-removed", at_the_line(
        R.SubprocessPlugin, "_overweight", "return is_too_heavy(",
        'return obj.get("type") != "event" and is_too_heavy('),
     ["event_weight"]),
    ("exact-check-of-events-removed (instrument)", at_the_line(
        R.SubprocessPlugin, "_overweight", "return is_too_heavy(",
        'return obj.get("type") != "event" and is_too_heavy('),
     ["weight"]),
    *both("count-without-colon", constant(W, "_NODE_BYTES", (b"[", b"{", b","))),
    *both("count-without-comma", constant(W, "_NODE_BYTES", (b"[", b"{", b":"))),
    *both("count-without-brackets", constant(W, "_NODE_BYTES", (b",", b":"))),
    ("digits-scan-removed", never("has_long_digit_run"), ["weight"]),
    ("digits-scan-removed (unit)", never("has_long_digit_run"), ["digits_runner"]),
    ("digits-scan-chunks-do-not-overlap", at_the_line(
        W, "has_long_digit_run", "SCAN_CHUNK + most]", "SCAN_CHUNK]"), ["unit_weight"]),
    # the log of what is refused, and a refused name cut: caps that no other fault saw
    ("log-names", constant(R._LimitedLog, "NAMES", HUGE), ["host"]),
    ("refused-name-cut", lambda mp: mp.setattr(R.shown, "__defaults__", (HUGE,)), ["host"]),
    # the cut of ``_refuse`` itself, at its line: a name of 60,000 characters is under the weight
    ("refuse-name-uncut (unit)", at_the_line(R.SubprocessPlugin, "_refuse", "name = shown(name)",
                                             "name = str(name)"), ["name_cut"]),
    ("refuse-name-uncut (instrument)", at_the_line(R.SubprocessPlugin, "_refuse",
                                                   "name = shown(name)", "name = str(name)"), ["host"]),
    ("last-words-cap", constant(R, "LAST_WORDS", 1 << 30), ["last_words"]),
    ("queue-bytes", bytes_off, ["queue"]),
    ("frame-cap", lambda mp: mp.setattr(F.is_too_big, "__defaults__", (256 * 1024 * 1024,)),
     ["peaks"]),
    # the further limits
    ("period-clamp", undone("period_s"), ["fuzz1"]),
    ("names-limit", constant(Collector, "names_limit", HUGE), ["defaults", "fuzz1"]),
    ("emitters-limit", constant(Collector, "emitters_limit", HUGE), ["defaults", "fuzz1"]),
    ("max-items", constant(F, "MAX_ITEMS", HUGE), ["peaks"]),
    ("marks-in-all", constant(S, "MARKS_LIMIT", HUGE), ["marks"]),
    ("door-keeps-bad-frames", old_hear, ["peaks", "three"]),
    ("emitter-eviction", lambda mp: mp.setattr(Collector, "_stale_emitter", lambda self: None),
     ["squat", "fuzz1"]),
    ("queue-new-state-names", lambda mp: mp.setattr(R._Writer, "_take_place",
                                                    lambda self, state, line: False),
     ["queue"]),
    *[(f"door-{field}", door("FIELD_MAX", field), ["peaks"])
      for field in ("instance", "emitter", "audience", "kind", "fragment", "as_of")],
    *[(f"door-item-{field}", door("ITEM_FIELD_MAX", field), ["peaks"])
      for field in ("id", "text", "since")],
]


@pytest.mark.parametrize("fault", FAULTS, ids=[one[0] for one in FAULTS])
def test_the_instrument_goes_red_when_one_cap_or_clamp_is_taken_out(
        fault, monkeypatch, work, bench):  # noqa: F811
    label, plant, entries = fault
    plugin = {"audiences_limit": HUGE} if label == "audiences-limit" else {}
    if plant is not None:
        plant(monkeypatch)
    seen = []
    for entry in entries:
        try:
            ENTRIES[entry](work, bench, **plugin) if plugin else ENTRIES[entry](work, bench)
        except AssertionError as why:
            print(f"{label}: red in {entry}: {str(why)[:150]}")
            return
        seen.append(entry)
    pytest.fail(f"{label}: the instrument stayed green in {seen}: the limit is not guarded")


def test_every_limit_of_a_text_is_in_a_fault_here():
    """A new text of a frame with a limit needs its own fault above."""
    planted = {label.removeprefix("door-").removeprefix("item-") for label, _, _ in FAULTS
               if label.startswith("door-")}
    assert planted >= set(FZ.LIMITS), sorted(set(FZ.LIMITS) - planted)
