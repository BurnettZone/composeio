"""The countdown's `<subject>/at` with another writer, on a REAL mosquitto.

Each scenario runs `real_guard/countdown_probe.py <scenario>` in a subprocess against
a throwaway broker it starts on 127.0.0.1, with H shortened to 6 s, and the test
asserts every judged ROW line says PASS. ROW0 of each scenario checks that the foreign
write actually reached the countdown's bus (retained, or live), so a probe whose
delivery never happened cannot pass.

  retained-before  another app's older `/at`, retained on the broker and handed back
                   by the subscribe `schedule()` makes, never replaces the new schedule
                   and is never re-sent as the countdown's own;
  live-after       a live write of `/at` by another app after `schedule()` is adopted
                   and ends the countdown's renewal.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys

import pytest

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "real_guard")
TREE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

pytestmark = pytest.mark.skipif(
    shutil.which("mosquitto") is None,
    reason="no `mosquitto` on PATH: the REAL-broker countdown rows were NOT run")


def _rows(scenario, tmp_path, stall_s=0):
    work = tmp_path / f"w-{scenario}"
    (work / "locks").mkdir(parents=True)
    env = dict(os.environ, QA_TREE=TREE, GUARD_WORK=str(work),
               PYTHONPATH=os.path.join(TREE, "python"),
               COMPOSEIO_LOCK_DIR=str(work / "locks"), PYTHONDONTWRITEBYTECODE="1",
               COUNTDOWN_PROBE_STALL_S=str(stall_s))
    r = subprocess.run([sys.executable, os.path.join(HERE, "countdown_probe.py"), scenario],
                       env=env, capture_output=True, text=True, timeout=120, cwd=str(work))
    out = r.stdout + r.stderr
    line = [l for l in out.splitlines() if "] composeio " in l]
    assert line and os.path.join(TREE, "python") in line[0], (
        "the probe did not import composeio from the tree under test:\n" + out[-800:])
    rows = [l for l in out.splitlines() if " ROW" in l]
    assert len(rows) == 4, f"the scenario did not judge all four rows:\n{out[-1500:]}"
    return rows, out


def test_a_foreign_target_retained_before_schedule_does_not_replace_it_on_a_real_broker(tmp_path):
    """The new schedule stands, nothing foreign is re-sent as the countdown's own, and
    `/in` counts to the new time."""
    rows, out = _rows("retained-before", tmp_path)
    assert all(": PASS" in r for r in rows), "\n".join(rows) + "\n" + out[-1500:]


def test_a_live_foreign_target_after_schedule_is_adopted_on_a_real_broker(tmp_path):
    """The live foreign write is adopted, `/in` counts to it, and the countdown sends
    no further `/at`."""
    rows, out = _rows("live-after", tmp_path)
    assert all(": PASS" in r for r in rows), "\n".join(rows) + "\n" + out[-1500:]


@pytest.mark.parametrize("scenario", ["retained-before", "live-after"])
def test_a_descheduled_probe_still_judges_the_derived_in_by_condition(scenario, tmp_path):
    """A slow CI runner (3-core macOS) can pause the probe between the last tick and the
    `/in` row. `/in` is derived once per tick, so the row must wait for a current value,
    not read the newest one at an arbitrary instant. Observed on CI as
    `ROW3 /in counts to the foreign time: FAIL 294` on the first attempt of #79-#81."""
    rows, out = _rows(scenario, tmp_path, stall_s=2.5)
    assert all(": PASS" in r for r in rows), "\n".join(rows) + "\n" + out[-1500:]
