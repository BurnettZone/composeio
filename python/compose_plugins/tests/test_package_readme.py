"""The package's README is its page on PyPI: an author with only that page finds the contract,
the dependency, the new manifest keys and the peers package there."""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

import compose_plugins

TOP = Path(__file__).resolve().parents[1]
README = (TOP / "README.md").read_text(encoding="utf-8")


def project() -> dict:
    return tomllib.loads((TOP / "pyproject.toml").read_text(encoding="utf-8"))["project"]


def test_the_readme_is_the_page_of_the_package():
    assert project()["readme"] == "README.md"


def test_the_readme_names_the_contract_of_this_version():
    assert compose_plugins.__version__.startswith("0.6.")
    assert re.search(r"\bContract v?0\.6\b", README), "the contract of 0.6 isn't named"
    assert not re.search(r"implementing the Shared Plug-in Contract v0\.5\b", README)


def test_the_readme_names_the_dependency_that_is_declared():
    declared = [d for d in project()["dependencies"] if d.startswith("composebus")]
    assert declared == ["composebus==0.1.6"]
    named = set(re.findall(r"composebus==[0-9.]+[0-9]", README))
    assert named == {"composebus==0.1.6"}


def test_the_readme_has_a_section_for_authors_with_the_new_keys():
    section = re.search(r"^## For plug-in authors\b.*?(?=^## )", README, re.M | re.S)
    assert section, "no section for plug-in authors"
    text = section.group(0)
    for word in ("`notices`", "`tab`", "`home_network`", "`Emitter`", "`Collector`",
                 "`Watchdog`", "help(compose_plugins.peers)"):
        assert word in text, word


def test_the_readme_example_is_the_one_of_the_package():
    """The example in the section is the doctest of ``compose_plugins.peers``, line for line."""
    import compose_plugins.peers as peers
    def example(text: str) -> "list[str]":
        return [line for line in text.splitlines() if line.startswith((">>>", "..."))]
    section = re.search(r"^## For plug-in authors\b.*?(?=^## )", README, re.M | re.S)
    assert section and len(example(peers.__doc__)) > 10
    assert example(section.group(0)) == example(peers.__doc__)


def test_the_module_table_has_peers():
    assert re.search(r"^\| `compose_plugins\.peers` \|", README, re.M)


def test_the_readme_says_how_to_go_back_to_0_5():
    assert "Before you go back to 0.5" in README
    assert "consent.jsonl" in README and "Keep a copy of the state folder" in README
