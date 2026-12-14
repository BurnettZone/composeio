"""The render engine spec's note on CI says what the merge queue's workflow does: that the render suite is run there."""
import pathlib
import re

import pytest

yaml = pytest.importorskip("yaml")

REPO = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "merge-queue.yml"
SPEC = REPO / "corpora" / "platform-specs" / "12-composeux-render-engine.lts"


def _note() -> str:
    [line] = [x for x in SPEC.read_text(encoding="utf-8").splitlines() if x.startswith("- limit-ci-render-not-run:")]
    return line


def _jobs_that_run(command: str) -> set:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    return {name for name, job in jobs.items() if any(command in s.get("run", "") for s in job["steps"])}


def test_the_workflow_runs_the_render_suite_and_the_verifier():
    """The premise of the note below: if this fails, the note is the thing to change back."""
    assert {"render", "render-x86-advisory"} <= _jobs_that_run("tests/render")
    assert {"render", "render-x86-advisory"} <= _jobs_that_run("composeio.render.conformance --verify")


def test_the_note_does_not_say_that_no_workflow_runs_them():
    note = _note()
    assert not re.search(r"\bnot run\b|\bare not run\b", note), note
    for name in ("merge-queue.yml", "`render`", "`macos`"):
        assert name in note, (name, note)
