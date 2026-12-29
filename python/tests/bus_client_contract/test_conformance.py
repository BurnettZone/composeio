"""Spec 109: the conformance nodes, the generated table and the release documentation.

CHOICES (the spec names the behaviour and the columns, no call): the tooling is
`composeio.bus_contract.conformance` with
  check_nodes(conformance_nodes, dev_nodes) -> {"undefined": [dev ids], "missing": {dev id: [fields]},
      "unnamed": [dev ids], "not_assessed": [node ids], "complete": [node ids]}
  derive_rows(implementation, requirements, dev_nodes, results, as_of) -> [row dicts with the column
      names of CFG-BCC-CONFORMANCE-TABLE]
  merge(run_rows, table_path) -> {"edited": [(requirement, implementation)]}; writes the TSV and a
      digest of each run beside it
  check_documented(dev_ids, release) -> {"result": "pass"|"fail"|"not-applicable", "missing": [...],
      "reason": text}; `release` is {"generated_docs": dir or None, "readme": path, "quickstart": path}
A node is a dict of its LTS keys.
"""
from __future__ import annotations

import csv

import pytest

from . import surface

NOT_BUILT = "spec 109 core not built"

DEV_FIELDS = ("spec-says", "code-does", "cause", "x-designer-can-count-on")


def _dev(ident, covers, **over):
    node = {"id": ident, "disposition": "accepted", "x-covers": list(covers), "spec-says": "s",
            "code-does": "c", "cause": "why", "x-designer-can-count-on": "d",
            "x-accepted-by": "architect", "x-accepted-on": "2026-12-29"}
    node.update(over)
    return {k: v for k, v in node.items() if v is not None}


def _impl(ident, *devs, **over):
    node = {"id": ident, "x-implementation": ident, "x-targets-contract": "0.1",
            "x-named-exception": list(devs)}
    node.update(over)
    return node


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_exception_declaration():
    tool = surface.tooling()
    good = _dev("DEV-GOOD", ["REQ-A"])
    report = tool.check_nodes([_impl("SYS-1", "DEV-NOWHERE")], [])
    assert report["undefined"] == ["DEV-NOWHERE"] and "SYS-1" not in report["complete"]
    report = tool.check_nodes([_impl("SYS-2", "DEV-NOCAUSE")], [_dev("DEV-NOCAUSE", ["REQ-A"], cause=None)])
    assert report["missing"] == {"DEV-NOCAUSE": ["cause"]} and "SYS-2" not in report["complete"]
    report = tool.check_nodes([_impl("SYS-3", "DEV-GOOD")], [good, _dev("DEV-ORPHAN", ["REQ-B"])])
    assert report["unnamed"] == ["DEV-ORPHAN"]
    report = tool.check_nodes([_impl("SYS-4", "DEV-GOOD")], [good])
    assert report["complete"] == ["SYS-4"]
    assert not report["undefined"] and not report["missing"] and not report["unnamed"]
    report = tool.check_nodes([_impl("SYS-5", "DEV-GOOD", **{"x-assessed": "no"})], [good])
    assert report["not_assessed"] == ["SYS-5"] and "SYS-5" not in report["complete"]


def _requirement(ident, **over):
    node = {"id": ident, "scenario": ident.replace("REQ-", "SCEN-"),
            "test": "test_" + ident.replace("REQ-", "scen_").lower().replace("-", "_"),
            "x-applies-to": "all"}
    node.update(over)
    return node


REQUIREMENTS = [
    _requirement("REQ-PASS"), _requirement("REQ-FAULT"), _requirement("REQ-COVERED"),
    _requirement("REQ-COVERED-2"), _requirement("REQ-OPEN"), _requirement("REQ-CPP", **{"x-applies-to": "cpp"}),
    _requirement("REQ-GUARD-ALL", **{"x-guards": ["REQ-COVERED", "REQ-COVERED-2"]}),
    _requirement("REQ-GUARD-SOME", **{"x-guards": ["REQ-COVERED", "REQ-OPEN"]}),
]
DEVS = [_dev("DEV-ONE", ["REQ-COVERED", "REQ-COVERED-2"])]


def _table(path):
    with open(path, newline="") as handle:
        return {row["requirement"]: row for row in csv.DictReader(handle, delimiter="\t")}


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_conformance_table_generated(tmp_path):
    tool = surface.tooling()
    table = tmp_path / "conformance.generated.tsv"

    def run(results):
        rows = tool.derive_rows("python", REQUIREMENTS, DEVS, results, "2026-12-29 abc1234")
        report = tool.merge(rows, table)
        return report, _table(table)

    passing = {r["test"]: "pass" for r in REQUIREMENTS
               if r["id"] in ("REQ-PASS", "REQ-FAULT")}
    report, rows = run(passing)
    assert not report["edited"] and "REQ-CPP" not in rows
    assert rows["REQ-PASS"]["status"] == rows["REQ-FAULT"]["status"] == "supported"
    assert (rows["REQ-COVERED"]["status"], rows["REQ-COVERED"]["reason"]) == ("named-exception", "DEV-ONE")
    assert rows["REQ-GUARD-ALL"]["status"] == "not-applicable" and rows["REQ-GUARD-ALL"]["reason"]
    assert rows["REQ-GUARD-SOME"]["status"] == "not-run"
    assert rows["REQ-OPEN"]["status"] == "not-run"

    faulted = dict(passing, test_scen_fault="fail")
    _, rows = run(faulted)
    assert (rows["REQ-FAULT"]["status"], rows["REQ-PASS"]["status"]) == ("not-yet", "supported")

    lines = table.read_text().splitlines()
    status = lines[0].split("\t").index("status")
    for index, line in enumerate(lines):
        cells = line.split("\t")
        if cells[0] == "REQ-OPEN":
            cells[status] = "supported"
            lines[index] = "\t".join(cells)
    table.write_text("\n".join(lines) + "\n")
    report, rows = run(faulted)
    assert ("REQ-OPEN", "python") in [tuple(x) for x in report["edited"]]
    assert rows["REQ-OPEN"]["status"] == "not-run"

    _, rows = run({})
    for name in ("REQ-PASS", "REQ-FAULT", "REQ-OPEN", "REQ-GUARD-SOME"):
        assert rows[name]["status"] == "not-run", name


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_exception_documented(tmp_path):
    tool = surface.tooling()
    ids = ["DEV-ONE", "DEV-TWO"]
    readme, quick = tmp_path / "README.md", tmp_path / "QUICKSTART.md"
    readme.write_text("DEV-ONE DEV-TWO")
    quick.write_text("DEV-ONE DEV-TWO")

    def release(name, text):
        docs = None
        if text is not None:
            docs = tmp_path / name
            docs.mkdir()
            (docs / "index.html").write_text(text)
        return {"generated_docs": docs, "readme": readme, "quickstart": quick}

    report = tool.check_documented(ids, release("full", "DEV-ONE and DEV-TWO"))
    assert report["result"] == "pass" and not report["missing"]
    report = tool.check_documented(ids, release("short", "DEV-ONE only"))
    assert report["result"] == "fail" and report["missing"] == ["DEV-TWO"]
    none = {"generated_docs": None, "readme": None, "quickstart": None}
    for case in (release("readme-only", None), none):
        report = tool.check_documented(ids, case)
        assert report["result"] == "not-applicable"
        assert report["reason"] == "no release has generated documentation"
