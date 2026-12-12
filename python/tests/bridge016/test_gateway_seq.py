"""Acceptance tests, CMP-GATEWAY-IDENTITY: the receiver's sequence check.

Covers REQ-SEQ-RECEIVER-CHECK: SeqChecker.observe(source, namespace, seq,
kind="event") -> (verdict, missing). Scenario ids are quoted in each docstring.

SeqChecker is imported from composebus.transport. The view names the class and
its method but not its module, so that module is this file's assumption.
"""

from __future__ import annotations


def test_scen_seq_duplicate_and_reorder_reported(ns):
    """SCEN-SEQ-DUPLICATE-AND-REORDER-REPORTED.

    A SeqChecker that has observed seq 5, 6 and 8 for one pair. seq 8 is observed
    again: "duplicate". Then seq 7: "reordered".
    """
    from composebus.transport import SeqChecker

    checker = SeqChecker()
    for seq in (5, 6, 8):
        checker.observe("fx-node", ns.fx_882, seq, kind="event")
    verdict, _ = checker.observe("fx-node", ns.fx_882, 8, kind="event")
    assert verdict == "duplicate"
    verdict, _ = checker.observe("fx-node", ns.fx_882, 7, kind="event")
    assert verdict == "reordered"


def test_scen_seq_gap_reported(ns):
    """SCEN-SEQ-GAP-REPORTED.

    A SeqChecker with observations of seq 5 then 6 for ("fx-node", "fx/882"). Then
    seq 8: the verdicts are "first", "ok", then "gap" with 1 missing.
    """
    from composebus.transport import SeqChecker

    checker = SeqChecker()
    assert checker.observe("fx-node", ns.fx_882, 5, kind="event")[0] == "first"
    assert checker.observe("fx-node", ns.fx_882, 6, kind="event")[0] == "ok"
    assert checker.observe("fx-node", ns.fx_882, 8, kind="event") == ("gap", 1)


def test_scen_seq_lossy_link_every_drop_reported(ns):
    """SCEN-SEQ-LOSSY-LINK-EVERY-DROP-REPORTED (acceptance test R5).

    A test link drops every third of 30 events from one source, each carrying the
    publisher's seq 1 to 30. The receiving side feeds the arrivals to a SeqChecker.
    The gap verdicts report 9 missing events in total. The tenth drop, seq 30, is
    the last event of the run and leaves no gap; the test lists it separately.
    """
    from composebus.transport import SeqChecker

    sent = list(range(1, 31))
    arrivals = [seq for seq in sent if seq % 3 != 0]  # LINK-TEST-LOSSY drops each 3rd

    checker = SeqChecker()
    missing_total = 0
    for seq in arrivals:
        verdict, missing = checker.observe("fx-node", ns.fx_882, seq, kind="event")
        if verdict == "gap":
            missing_total += missing

    assert missing_total == 9
    dropped_last = [seq for seq in sent if seq not in arrivals]
    assert dropped_last == [3, 6, 9, 12, 15, 18, 21, 24, 27, 30]
    # seq 30 is the tenth drop and the last event: it is named, and no verdict
    # reports it, since no later arrival reveals a gap after it.
    assert dropped_last[-1] == 30


def test_scen_seq_pairs_independent(ns):
    """SCEN-SEQ-PAIRS-INDEPENDENT.

    A SeqChecker with two sources, fx-a and fx-b, each publishing on fx/882 with its
    own counter. Their messages are observed interleaved, each counter rising by 1.
    Every verdict after each source's first is "ok", and no "gap" is reported.
    """
    from composebus.transport import SeqChecker

    checker = SeqChecker()
    seen: dict = {}
    for seq in (1, 2, 3, 4):
        for source in ("fx-a", "fx-b"):
            verdict, _ = checker.observe(source, ns.fx_882, seq, kind="event")
            if seq == 1:
                assert verdict == "first", source
            else:
                assert verdict == "ok", (source, seq)
            seen.setdefault(source, []).append(verdict)
    assert all("gap" not in v for v in seen.values())


def test_scen_seq_zero_and_wrap(ns):
    """SCEN-SEQ-ZERO-AND-WRAP.

    A SeqChecker observes, for one pair: an EVENT with seq 0, a STATE with seq 7,
    EVENT seq 100, 101 and 50, then EVENT seq 3,000,000,000 followed by seq 1. The
    verdicts are "unchecked", "unchecked", "first", "ok", "reordered", then "gap"
    for 3,000,000,000 and "restart" for 1.
    """
    # [REQ-SEQ-RECEIVER-CHECK]: SeqChecker compares seqs as unsigned 32-bit integers. A step
    # forward of 1 is "ok", a larger step forward is "gap" with missing = step - 1,
    # the same seq again is "duplicate", a step backward of at most 2^31 is
    # "reordered", and a step backward of more than 2^31 is "restart". So 101 to
    # 3,000,000,000 is a forward step ("gap"), and 3,000,000,000 to 1 is a backward
    # step of 2,999,999,999 ("restart"). A 32-bit wrap reads as one "restart".
    from composebus.transport import SeqChecker

    checker = SeqChecker()
    assert checker.observe("fx-node", ns.fx_882, 0, kind="event")[0] == "unchecked"
    assert checker.observe("fx-node", ns.fx_882, 7, kind="state")[0] == "unchecked"
    assert checker.observe("fx-node", ns.fx_882, 100, kind="event")[0] == "first"
    assert checker.observe("fx-node", ns.fx_882, 101, kind="event")[0] == "ok"
    assert checker.observe("fx-node", ns.fx_882, 50, kind="event")[0] == "reordered"
    assert checker.observe("fx-node", ns.fx_882, 3_000_000_000,
                           kind="event")[0] == "gap"
    assert checker.observe("fx-node", ns.fx_882, 1, kind="event")[0] == "restart"
