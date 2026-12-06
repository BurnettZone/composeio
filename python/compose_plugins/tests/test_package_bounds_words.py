"""What a plug-in author and a host's author read about the bounds of 0.6.0: the sender's word
in the ``emitter`` field, ``data_dir`` sparing a plug-in's own value, the host asking
``Host.data_dir`` at every enable and resume, and the new limits; in the docstrings, the
package README's section for authors and the changelog."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

TOP = Path(__file__).resolve().parents[1]
README = (TOP / "README.md").read_text(encoding="utf-8")
CHANGELOG = (TOP / "CHANGELOG.md").read_text(encoding="utf-8")


def release(version: str = "0.6.0") -> str:
    found = re.search(rf"^## {re.escape(version)}\b.*?(?=^## )", CHANGELOG, re.M | re.S)
    assert found, version
    return " ".join(found.group(0).split())


def authors() -> str:
    found = re.search(r"^## For plug-in authors\b.*?(?=^## )", README, re.M | re.S)
    assert found
    return " ".join(found.group(0).split())


def flat(text: "str | None") -> str:
    return " ".join((text or "").split())


@pytest.mark.parametrize("where", ["changelog", "readme", "collector", "watchdog"])
def test_the_emitter_is_said_to_be_the_senders_word(where):
    from compose_plugins.peers import Collector, Watchdog
    text = {"changelog": release, "readme": authors, "collector": lambda: flat(Collector.__doc__),
            "watchdog": lambda: flat(Watchdog.__doc__)}[where]()
    assert "sender's own word" in text
    assert "Watchdog" in text
    assert any(what in text for what in ("fooled", "hides one", "hide one")), text


def test_the_changelog_says_that_data_dir_spares_a_plugins_own_value():
    text = release()
    assert "only on a plug-in that has no value of its own" in text
    assert "finds its value replaced" not in text


def test_the_changelog_says_that_host_data_dir_is_asked_at_every_enable_and_resume():
    assert "`Host.data_dir(domain)` is now asked at every `enable` and `resume`" in release()


@pytest.mark.parametrize("word", ["emitters_limit", "too-many-emitters", "256 KiB",
                                  "clock-out-of-range", "for a day"])
def test_the_new_limits_are_named_for_authors_and_in_the_changelog(word):
    assert word in authors() and word in release()
