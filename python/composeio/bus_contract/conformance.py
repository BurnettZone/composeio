"""The conformance tooling of spec 109: the checks of the conformance and DEV- nodes
(REQ-BCC-EXCEPTION-DECLARATION), the rows of the generated table and its merge
(REQ-BCC-CONFORMANCE-TABLE-GENERATED, CFG-BCC-CONFORMANCE-TABLE) and the check of a release's
generated documentation (REQ-BCC-EXCEPTION-DOCUMENTED). A node is a dict of its LTS keys.

The table is written by the test runs and by nothing else: `derive_rows` turns one run's results
into the rows of one implementation and `merge` joins them into the one table, keeps the rows of
every other implementation, and records a digest of each implementation's rows beside it, so that
a row changed by hand is reported (and overwritten by the next run of its implementation).
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
from pathlib import Path

from .spec109 import REQUIREMENTS

COLUMNS = ("requirement", "x-applies-to", "implementation", "status", "reason", "test",
           "last result", "as-of")
EMPTY = "EMPTY"
DEV_FIELDS = ("spec-says", "code-does", "cause", "x-designer-can-count-on", "x-covers")
ACCEPTED_FIELDS = ("x-accepted-by", "x-accepted-on")
NODE_FIELDS = ("x-implementation", "x-targets-contract")
NO_DOCS = "no release has generated documentation"
#: The x-implementation of SYS-BCC-CONFORMANCE-PY.
PYTHON_IMPLEMENTATION = "Python: composebus and composeio"
LANGUAGES = (("python", "python"), ("cpp", "cpp"), ("esp32", "cpp"), ("js", "js"),
             ("javascript", "js"), ("browser", "js"))


def requirements() -> list:
    """The requirements of spec 109 as nodes: id, scenario, test and x-applies-to."""
    return [{"id": req, "scenario": req.replace("REQ-", "SCEN-", 1), "test": test_name(req),
             "x-applies-to": applies} for req, applies in REQUIREMENTS]


def test_name(requirement: str) -> str:
    return "test_" + requirement.replace("REQ-", "scen_", 1).lower().replace("-", "_")



# -- REQ-BCC-EXCEPTION-DECLARATION ---------------------------------------------------------------
def check_nodes(conformance_nodes, dev_nodes) -> dict:
    defined = {d["id"]: d for d in dev_nodes}
    report = {"undefined": [], "missing": {}, "unnamed": [], "not_assessed": [], "complete": []}
    named: set = set()
    for node in conformance_nodes:
        devs = list(node.get("x-named-exception") or [])
        named.update(devs)
        complete = _node_complete(node, devs, defined, report)
        if str(node.get("x-assessed", "yes")).strip().lower() == "no":
            report["not_assessed"].append(node["id"])
        elif complete:
            report["complete"].append(node["id"])
    report["unnamed"] = [d for d in defined if d not in named]
    return report


def _node_complete(node, devs, defined, report) -> bool:
    complete = True
    missing = [f for f in NODE_FIELDS if not node.get(f)]
    if missing:
        report["missing"][node["id"]] = missing
        complete = False
    for dev in devs:
        if dev not in defined:
            report["undefined"].append(dev)
            complete = False
            continue
        missing = dev_missing(defined[dev])
        if missing:
            report["missing"][dev] = missing
            complete = False
    return complete


def dev_missing(dev) -> list:
    fields = DEV_FIELDS + (ACCEPTED_FIELDS if dev.get("disposition") == "accepted" else ())
    return [f for f in fields if not dev.get(f)]


# -- REQ-BCC-CONFORMANCE-TABLE-GENERATED ---------------------------------------------------------
def language_of(implementation: str) -> str:
    text = implementation.lower()
    return next((lang for word, lang in LANGUAGES if word in text), text)


def derive_rows(implementation, requirements, dev_nodes, results, as_of) -> list:
    """The rows of `implementation` from one run. `results` maps a test name to "pass" or "fail";
    a test with no result is not-run. `dev_nodes` are the DEV- nodes its conformance node names. A
    requirement may carry `x-not-applicable-reason` when its check has nothing to examine."""
    language = language_of(implementation)
    covered = {req: dev["id"] for dev in dev_nodes for req in dev.get("x-covers") or ()}
    rows = []
    for req in requirements:
        applies = req.get("x-applies-to") or "all"
        if applies not in ("all", language):
            continue
        row = {"requirement": req["id"], "x-applies-to": applies, "implementation": implementation}
        row.update(_status(req, covered, results, as_of))
        rows.append(row)
    return rows


def _status(req, covered, results, as_of) -> dict:
    test = req.get("test") or test_name(req["id"])
    result = results.get(test)
    last = result if result in ("pass", "fail") else "not-run"
    ran = {"last result": last, "as-of": as_of if last != "not-run" else EMPTY, "test": test}
    guards = list(req.get("x-guards") or ())
    if req["id"] in covered:
        return {**ran, "status": "named-exception", "reason": covered[req["id"]],
                "test": covered[req["id"]]}
    if guards and all(g in covered for g in guards):
        return {**ran, "status": "not-applicable",
                "reason": "every requirement it guards is a named exception: " + ", ".join(guards)}
    if req.get("x-not-applicable-reason"):
        return {**ran, "status": "not-applicable", "reason": req["x-not-applicable-reason"]}
    status = {"pass": "supported", "fail": "not-yet"}.get(last, "not-run")
    return {**ran, "status": status, "reason": EMPTY}


def merge(run_rows, table_path) -> dict:
    """Join one run's rows into the table at `table_path`; report every row changed by hand.

    Changed by hand is any of: a row whose content differs from what its run wrote; a row that
    no run wrote (its implementation has no digest), which is also dropped, since the table holds
    only what runs wrote; and a row a run wrote that is no longer in the table (deleted). The
    report gives (requirement, implementation) for each in `edited`, and the deleted ones again
    in `deleted` and the unwritten ones in `unwritten`."""
    path = Path(table_path)
    digest_path = path.with_name(path.name + ".digest.json")
    existing = read_table(path)
    digests = json.loads(digest_path.read_text()) if digest_path.exists() else {}
    changed, unwritten, deleted = _hand_edits(existing, digests)
    ran = {row["implementation"] for row in run_rows}
    rows = [row for row in existing if row["implementation"] not in ran
            and row["implementation"] in digests] + list(run_rows)
    write_table(path, rows)
    for implementation in ran:
        mine = [row for row in run_rows if row["implementation"] == implementation]
        digests[implementation] = {"run": _rows_hash(mine),
                                   "rows": {row["requirement"]: _row_hash(row) for row in mine}}
    digest_path.write_text(json.dumps(digests, indent=1, sort_keys=True) + "\n")
    return {"edited": changed + unwritten + deleted, "deleted": deleted, "unwritten": unwritten,
            "rows": len(rows)}


def _hand_edits(existing, digests):
    changed, unwritten = [], []
    for row in existing:
        key = (row["requirement"], row["implementation"])
        digest = digests.get(row["implementation"])
        if digest is None:
            unwritten.append(key)
        elif digest["rows"].get(row["requirement"]) != _row_hash(row):
            changed.append(key)
    present = {(row["requirement"], row["implementation"]) for row in existing}
    deleted = [(requirement, implementation) for implementation, digest in sorted(digests.items())
               for requirement in digest["rows"] if (requirement, implementation) not in present]
    return changed, unwritten, deleted


def read_table(path) -> list:
    path = Path(path)
    if not path.exists():
        return []
    with open(path, newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle, delimiter="\t")]


def write_table(path, rows) -> None:
    with open(path, "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS, delimiter="\t", lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({c: row.get(c, EMPTY) for c in COLUMNS})


def _row_hash(row) -> str:
    return hashlib.sha256("\t".join(str(row.get(c, "")) for c in COLUMNS).encode()).hexdigest()


def _rows_hash(rows) -> str:
    return hashlib.sha256("\n".join(_row_hash(r) for r in rows).encode()).hexdigest()


# -- REQ-BCC-EXCEPTION-DOCUMENTED ----------------------------------------------------------------
def check_documented(dev_ids, release) -> dict:
    """Each DEV- id in the release's generated documentation, and nowhere else: a README or a
    quickstart is never searched."""
    docs = release.get("generated_docs") if release else None
    if not docs or not Path(docs).is_dir():
        return {"result": "not-applicable", "missing": [], "reason": NO_DOCS}
    text = "\n".join(_read(p) for p in sorted(Path(docs).rglob("*")) if p.is_file())
    missing = [d for d in dev_ids if not re.search(rf"(?<![A-Z0-9-]){re.escape(d)}(?![A-Z0-9-])", text)]
    reason = f"not in the generated documentation: {', '.join(missing)}" if missing else EMPTY
    return {"result": "fail" if missing else "pass", "missing": missing, "reason": reason}


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


# -- the run's own table (the pytest hook of the scenario tests calls this) -----------------------
def write_run(results: dict, table_path, as_of: str, implementation=PYTHON_IMPLEMENTATION) -> dict:
    """Derive this run's rows of spec 109 for `implementation` and merge them into the table.
    Python names no DEV- node and no release with generated documentation, so
    REQ-BCC-EXCEPTION-DOCUMENTED is not-applicable for it."""
    reqs = requirements()
    for req in reqs:
        if req["id"] == "REQ-BCC-EXCEPTION-DOCUMENTED":
            req["x-not-applicable-reason"] = check_documented([], None)["reason"]
    rows = derive_rows(implementation, reqs, [], results, as_of)
    return merge(rows, table_path)
