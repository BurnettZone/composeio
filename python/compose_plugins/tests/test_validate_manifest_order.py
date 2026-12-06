"""The ORDER of ``validate_manifest``: what it checks first, the ordered list of
refusals for a manifest with many faults, which collaborators it calls (and in
which order, and when it does not call them), and what it returns.

The other test files name the ONE field each fault refuses. This file pins the
whole ordered list (field and message) and the calls around it, so a change to
the validator's structure that reorders, drops or doubles a check fails here.
Every value is synthetic.
"""
from __future__ import annotations

import copy

import pytest

import compose_plugins.manifest as manifest_module
from compose_plugins.errors import (ContractVersionRefused, HostNameRefused,
                                    ManifestRefused, Refusal)
from compose_plugins.manifest import NO_PACKAGE, Manifest, validate_manifest

from conftest import empty_section, valid_manifest

_NOT_DEFINED = ("defined from contract 0.{minor}; this manifest states contract {stated!r}, "
                "which does not define it (a manifest is read by the contract it states)")
_MISSING = "required field missing"
_NOT_BUILT = ("missing — the manifest is not built (run `compose-plugin build`; "
              "config_schema is always present in a built manifest)")
_BAD_HOST_KEY = ("host name {key!r} is refused: a host name matches ^[a-z][a-z0-9_]*$ and "
                 "is never 'bus', 'code' or 'permission' (the prefixes of the built-in "
                 "grant forms)")
_BLANK = ("{value!r} must be a non-empty string (at least one character that is neither "
          "whitespace nor a Unicode format character)")
_NO_PACKAGE = ("{value!r} cannot be checked without the package (validate with the "
               "PackageSource it came from)")


def validate(m, host="composeio", package=NO_PACKAGE, section_validator=empty_section, **kw):
    return validate_manifest(m, host=host, section_validator=section_validator,
                             package=package, **kw)


def refusals(m, **kw):
    """The ordered (field, message) pairs of the refusal."""
    with pytest.raises(ManifestRefused) as ei:
        validate(m, **kw)
    return [(r.field, r.message) for r in ei.value.refusals]


class RecordingPackage:
    """A package stand-in that records each question the validator asks it."""

    kind = "directory"

    def __init__(self, events, *, has_directory=True):
        self.events = events
        self.answer = has_directory

    def has_directory(self, relpath):
        self.events.append(("has_directory", relpath))
        return self.answer


def recording_section(events, result=()):
    def section_validator(section):
        events.append(("section", section))
        return list(result)
    return section_validator


@pytest.fixture
def recorded_eula(monkeypatch):
    """Replace the EULA reader the validator calls by one that records."""
    events = []

    def read_eula(package, relpath):
        events.append(("read_eula", package, relpath))

    monkeypatch.setattr(manifest_module, "read_eula", read_eula)
    return events


def manifest_0_5(**edits):
    m = valid_manifest()
    m["contract"] = "0.5"
    m.update(edits)
    return m


# --------------------------------------------------------------------------- #
# The arguments are checked in a fixed order, before the manifest is read.
# --------------------------------------------------------------------------- #
def test_host_name_is_checked_before_everything_else():
    with pytest.raises(HostNameRefused):
        validate_manifest(None, host="Bad", section_validator=None, package=NO_PACKAGE)


def test_section_validator_is_checked_before_the_manifest_type():
    with pytest.raises(TypeError) as ei:
        validate_manifest(None, host="composeio", section_validator=None, package=NO_PACKAGE)
    assert str(ei.value) == ("validate_manifest: section_validator is required "
                             "(each host validates its own section)")


@pytest.mark.parametrize("value, type_name", [
    (None, "NoneType"), ([], "list"), ("text", "str"), (3, "int"), (1.5, "float"),
    (True, "bool"), ((), "tuple")])
def test_non_object_manifest_is_one_refusal(value, type_name):
    assert refusals(value) == [("(manifest)", f"must be a JSON object, got {type_name}")]


def test_a_dict_subclass_is_read_as_an_object():
    class Sub(dict):
        pass
    m = Sub(valid_manifest())
    assert validate(m).data is m


# --------------------------------------------------------------------------- #
# The contract version: first and alone, chained to its cause.
# --------------------------------------------------------------------------- #
EVERY_FAULT_0_1 = {
    "contract": "0.1", "domain": "Bad-Domain", "name": " \t", "version": "1.0",
    "description": "two\nlines", "documentation": "http://example.invalid/doc",
    "issue_tracker": "ftp://example.invalid/issues",
    "codeowners": ["@ok-user", "no-at", 7],
    "requirements": ["ok-pkg==1.0.0", "loose>=1.0", "Compose_Plugins==1.0.0", None],
    "run": {"form": "container", "entry": "no-colon", "extra": 1},
    "isolation_floor": ["inprocess"], "config_schema": [],
    "bus": {"publishes": "x", "read": []},
    "standard_questions": "../outside",
    "permissions": [],
    "license": 5, "eula": 5, "capabilities": 5, "warnings": 5, "may_not_embed": 5, "ui": 5,
    "hosts": {"composeio": {}, "Bad Host": {}, "bus": {}},
    "upgrade": {}, "mqtt": True, "ports": [], "something_else": None,
}


@pytest.mark.parametrize("contract, message", [
    ("0.9", "REFUSED — the manifest is written against contract 0.9, this host implements "
            "contract 0.6 (newer MINOR; this host cannot read it)"),
    ("1.0", "REFUSED — the manifest is written against contract 1.0, this host implements "
            "contract 0.6 (different MAJOR)"),
    ("1", 'REFUSED — \'1\' is malformed (expected "MAJOR.MINOR", for example "0.1")'),
    (None, 'REFUSED — None is not a string (expected "MAJOR.MINOR")'),
    (0.5, 'REFUSED — 0.5 is not a string (expected "MAJOR.MINOR")'),
])
def test_contract_is_refused_first_and_alone(contract, message, recorded_eula):
    events = recorded_eula
    m = dict(copy.deepcopy(EVERY_FAULT_0_1), contract=contract, standard_questions="questions",
             eula="EULA.txt")
    with pytest.raises(ManifestRefused) as ei:
        validate(m, package=RecordingPackage(events),
                 section_validator=recording_section(events))
    assert [(r.field, r.message) for r in ei.value.refusals] == [("contract", message)]
    assert isinstance(ei.value.__cause__, ContractVersionRefused)
    assert ei.value.__cause__.manifest == contract
    assert events == []          # nothing else was read, nobody else was asked


def test_missing_contract_is_refused_first_and_alone():
    m = copy.deepcopy(EVERY_FAULT_0_1)
    del m["contract"]
    with pytest.raises(ManifestRefused) as ei:
        validate(m)
    assert [(r.field, r.message) for r in ei.value.refusals] == [
        ("contract", 'REFUSED — the required field is missing (expected a string "MAJOR.MINOR")')]
    assert isinstance(ei.value.__cause__, ContractVersionRefused)
    assert refusals({}) == [(r.field, r.message) for r in ei.value.refusals]


def test_host_contract_argument_is_the_version_compared_against():
    m = valid_manifest()
    m["contract"] = "0.2"
    assert refusals(m, host_contract="0.1") == [
        ("contract", "REFUSED — the manifest is written against contract 0.2, this host "
                     "implements contract 0.1 (newer MINOR; this host cannot read it)")]
    validate(m, host_contract="0.2")


# --------------------------------------------------------------------------- #
# The ordered list of refusals.
# --------------------------------------------------------------------------- #
def test_every_fault_at_once_in_a_0_1_manifest_is_refused_in_this_order():
    m = copy.deepcopy(EVERY_FAULT_0_1)
    before = copy.deepcopy(m)
    got = refusals(m)
    assert m == before                              # the manifest is not changed
    codeowner = "is not '@user' or '@org/team' (must match ^@[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)?$)"
    pin = "is not an exact pin 'name==version' (contract 0.1 accepts == only)"
    assert got == [
        # keys of a later contract than the one stated: named, their values not read
        ("license", _NOT_DEFINED.format(minor=2, stated="0.1")),
        ("eula", _NOT_DEFINED.format(minor=2, stated="0.1")),
        ("capabilities", _NOT_DEFINED.format(minor=3, stated="0.1")),
        ("warnings", _NOT_DEFINED.format(minor=3, stated="0.1")),
        ("may_not_embed", _NOT_DEFINED.format(minor=4, stated="0.1")),
        ("ui", _NOT_DEFINED.format(minor=5, stated="0.1")),
        # unknown and reserved keys, in the manifest's own key order
        ("upgrade", "reserved for v0.2 (the upgrade block) — not in contract 0.1; "
                    "a manifest carrying it is refused"),
        ("mqtt", "reserved name (Home Assistant integration manifest) — not in contract 0.1; "
                 "a manifest carrying it is refused"),
        ("ports", "reserved name (Home Assistant) — not in contract 0.1; "
                  "a manifest carrying it is refused"),
        ("something_else", "unknown key — contract 0.1 does not define it; refused"),
        # field values, in the validator's field order
        ("domain", "'Bad-Domain' must be a string matching ^[a-z][a-z0-9_]*$"),
        ("name", _BLANK.format(value=" \t")),
        ("version", "'1.0' is not a SemVer version (contract 0.1 accepts SemVer only, "
                    "for example 1.0.0)"),
        ("description", "'two\\nlines' must be ONE line (it contains a line or paragraph "
                        "separator)"),
        ("documentation", "'http://example.invalid/doc' must be an https:// URL "
                          "(contract 0.1 accepts https only)"),
        ("issue_tracker", "'ftp://example.invalid/issues' must be a URL (http:// or https://)"),
        ("codeowners[1]", f"'no-at' {codeowner}"),
        ("codeowners[2]", f"7 {codeowner}"),
        ("requirements[1]", f"'loose>=1.0' {pin}"),
        ("requirements[2]", "'Compose_Plugins==1.0.0' names 'Compose_Plugins' (PEP 503: "
                            "'compose-plugins'), a package the HOST provides (composebus, "
                            "compose-plugins, composeio); a plug-in may not require it"),
        ("requirements[3]", f"None {pin}"),
        ("run.extra", "unknown key — contract 0.1 does not define it; refused"),
        ("run.form", "'container' is reserved for v0.2; only 'python' is valid in contract 0.1"),
        ("run.entry", "'no-colon' is not of the form 'module:object' (a Python entry-point "
                      "object reference, for example 'hello_world.plugin:HelloWorld')"),
        ("isolation_floor", "['inprocess'] must be one of ['inprocess', 'subprocess']"),
        ("config_schema", "must be a JSON Schema object, got list"),
        ("bus.read", "reserved for v0.2 (the selector-scoped bus permission form) — "
                     "not in contract 0.1; refused"),
        ("bus.publishes", "'x' must be a list of {namespace, type}"),
        ("bus.subscribes", "required field missing (use [] for none)"),
        ("standard_questions", "'../outside' contains '..' (it must stay inside the package)"),
        ("permissions", "[] must be an object {network, filesystem}"),
        ("hosts.Bad Host", _BAD_HOST_KEY.format(key="Bad Host")),
        ("hosts.bus", _BAD_HOST_KEY.format(key="bus")),
    ]


def test_every_later_field_at_fault_in_a_0_5_manifest_is_refused_in_this_order():
    m = {
        "contract": "0.5", "domain": "sample_plugin", "name": "Sample", "version": "1.0.0",
        "description": "", "documentation": "https://example.invalid/doc",
        "requirements": [], "run": {"form": "ruby"}, "config_schema": {},
        "standard_questions": "questions",
        "license": "MIT AND", "eula": "/abs.txt", "capabilities": "x", "warnings": {},
        "may_not_embed": "yes", "ui": {"port_arg": "--port", "ui_path": "nope", "other": 1},
        "hosts": {"composeio": {"port_arg": "--port {port}", "left": 1}},
    }
    assert refusals(m) == [
        ("description", _BLANK.format(value="")),
        ("run.entry", _MISSING),
        ("run.form", "'ruby' is not valid; only 'python' is valid in contract 0.1"),
        ("standard_questions", _NO_PACKAGE.format(value="questions")),
        ("license", "'MIT AND' is not an SPDX license expression: unexpected text at "
                    "character 4 (operators are AND, OR and WITH, upper-case, with one "
                    "space on each side)"),
        ("eula", "'/abs.txt' is absolute (it must be a relative path inside the package)"),
        ("capabilities", "'x' must be a list of capability tokens"),
        ("warnings", "{} must be a list of {id, title, text} objects"),
        ("may_not_embed", "'yes' must be a JSON boolean (true or false)"),
        ("ui.other", "unknown key 'other' in ui (the keys are port_arg, ui_path, "
                     "health_path; names are case-sensitive)"),
        ("ui.port_arg", "'--port' must contain the literal placeholder {port} in some token"),
        ("ui.ui_path", "'nope' must be a string starting with '/'"),
        # the ui was refused, so the host section is NOT compared with it
        ("hosts.composeio", "{'port_arg': '--port {port}', 'left': 1} — this test host's "
                            "section holds nothing in v0.1"),
    ]


@pytest.mark.parametrize("contract", ["0.1", "0.2", "0.3", "0.4", "0.5"])
def test_a_manifest_of_one_key_is_refused_for_each_missing_field_in_order(contract):
    assert refusals({"contract": contract}) == [
        ("domain", _MISSING), ("name", _MISSING), ("version", _MISSING),
        ("description", _MISSING), ("documentation", _MISSING), ("requirements", _MISSING),
        ("run", _MISSING), ("hosts", _MISSING), ("config_schema", _NOT_BUILT)]


@pytest.mark.parametrize("stated, minors", [
    ("0.1", [2, 2, 3, 3, 4, 5]), ("0.2", [3, 3, 4, 5]), ("0.3", [4, 5]), ("0.4", [5]),
    ("0.5", [])])
def test_a_later_field_is_named_and_its_value_not_read(stated, minors):
    """Each later field holds a value its own check would refuse; under an earlier
    stated contract only the key is named, under its own contract the value is."""
    m = valid_manifest()
    m.update(contract=stated, license=5, eula="/abs", capabilities=5, warnings=5,
             may_not_embed=5, ui=5)
    keys = ["license", "eula", "capabilities", "warnings", "may_not_embed", "ui"]
    read = keys[:len(keys) - len(minors)]
    named = keys[len(read):]
    value_refusals = {
        "license": "5 must be a string (an SPDX license expression)",
        "eula": "'/abs' is absolute (it must be a relative path inside the package)",
        "capabilities": "5 must be a list of capability tokens",
        "warnings": "5 must be a list of {id, title, text} objects",
        "may_not_embed": "5 must be a JSON boolean (true or false)",
        "ui": "5 must be an object {port_arg, ui_path, health_path}",
    }
    assert refusals(m) == (
        [(k, _NOT_DEFINED.format(minor=n, stated=stated)) for k, n in zip(named, minors)]
        + [(k, value_refusals[k]) for k in read])


def test_keys_that_are_not_strings_are_named_as_they_are():
    m = valid_manifest()
    m[1] = "x"
    m["hosts"] = {1: {}, "composeio": {}}
    assert refusals(m) == [
        (1, "unknown key — contract 0.1 does not define it; refused"),
        ("hosts.1", _BAD_HOST_KEY.format(key=1))]


def test_unhashable_values_where_a_word_is_expected_are_refused_not_raised():
    m = valid_manifest()
    m["run"] = {"form": ["python"], "entry": 3}
    m["isolation_floor"] = {}
    assert refusals(m) == [
        ("run.form", "['python'] is not valid; only 'python' is valid in contract 0.1"),
        ("run.entry", "3 is not of the form 'module:object' (a Python entry-point object "
                      "reference, for example 'hello_world.plugin:HelloWorld')"),
        ("isolation_floor", "{} must be one of ['inprocess', 'subprocess']")]


@pytest.mark.parametrize("field, value, message", [
    ("name", 5, _BLANK.format(value=5)),
    ("description", None, _BLANK.format(value=None)),
    ("codeowners", "@user", "'@user' must be a list of '@user' or '@org/team' strings"),
    ("requirements", {}, "{} must be a list of exact pins ('name==version'; may be [])"),
    ("run", [], "[] must be an object {form, entry}"),
    ("config_schema", None, "must be a JSON Schema object, got NoneType"),
    ("standard_questions", 5, "5 must be a string path"),
    ("standard_questions", "", "'' is empty"),
    ("standard_questions", "/abs", "'/abs' is absolute (it must be a relative path inside "
                                   "the package)"),
    ("hosts", [], "[] must be an object with at least one host key"),
    ("hosts", {}, "must have at least one host key (it is empty)"),
    ("hosts", {"other_host": {}}, "not supported on host composeio"),
])
def test_one_wrong_value_is_one_refusal_with_this_text(field, value, message):
    m = valid_manifest()
    m[field] = value
    assert refusals(m) == [(field, message)]


def test_empty_run_object_names_both_missing_keys_in_order():
    m = valid_manifest()
    m["run"] = {}
    assert refusals(m) == [("run.form", _MISSING), ("run.entry", _MISSING)]


def test_bus_namespace_is_not_tied_to_a_refused_domain():
    """With a refused domain the own-namespace rule has no domain to compare with:
    the bus block is still checked, and the domain is the only refusal."""
    m = valid_manifest()
    m["domain"] = "Bad-Domain"
    assert [f for f, _ in refusals(m)] == ["domain"]
    m["domain"] = "other_plugin"
    assert [f for f, _ in refusals(m)] == [
        "bus.publishes[0].namespace", "bus.publishes[1].namespace",
        "bus.subscribes[0].namespace"]


# --------------------------------------------------------------------------- #
# The collaborators: who is asked, in which order, and who is not asked.
# --------------------------------------------------------------------------- #
def test_package_then_eula_then_section_validator_are_asked_in_this_order(recorded_eula):
    events = recorded_eula
    package = RecordingPackage(events)
    m = manifest_0_5(standard_questions="questions", eula="legal/EULA.txt",
                     hosts={"composeio": {"k": 1}, "other_host": {"other": 2}})
    result = validate(m, package=package, section_validator=recording_section(events))
    assert events == [("has_directory", "questions"),
                      ("read_eula", package, "legal/EULA.txt"),
                      ("section", {"k": 1})]
    assert events[2][1] is m["hosts"]["composeio"]      # the section itself, not a copy
    assert result.data is m


def test_package_is_asked_for_the_directory_once_and_its_no_is_a_refusal():
    events = []
    m = valid_manifest()
    m["standard_questions"] = "questions"
    assert refusals(m, package=RecordingPackage(events, has_directory=False)) == [
        ("standard_questions", "'questions' does not exist as a directory inside the package")]
    assert events == [("has_directory", "questions")]


@pytest.mark.parametrize("value", [5, "", "/abs", "a/../b", "C:\\questions"])
def test_package_is_not_asked_about_a_path_refused_by_its_shape(value):
    events = []
    m = valid_manifest()
    m["standard_questions"] = value
    assert [f for f, _ in refusals(m, package=RecordingPackage(events))] == ["standard_questions"]
    assert events == []


def test_without_a_package_the_paths_are_refused_and_nothing_is_read(recorded_eula):
    m = manifest_0_5(standard_questions="questions", eula="EULA.txt")
    assert refusals(m) == [("standard_questions", _NO_PACKAGE.format(value="questions")),
                           ("eula", _NO_PACKAGE.format(value="EULA.txt"))]
    assert recorded_eula == []


def test_eula_is_not_read_when_its_path_is_refused_or_its_contract_is_earlier(recorded_eula):
    events = recorded_eula
    package = RecordingPackage(events)
    assert [f for f, _ in refusals(manifest_0_5(eula="../EULA.txt"), package=package)] == ["eula"]
    m = valid_manifest()
    m["eula"] = "EULA.txt"                             # states contract 0.1
    assert refusals(m, package=package) == [("eula", _NOT_DEFINED.format(minor=2, stated="0.1"))]
    assert events == []


def test_refusals_of_the_eula_reader_keep_their_place_and_their_order(monkeypatch):
    def read_eula(package, relpath):
        raise ManifestRefused([Refusal("eula", "first"), Refusal("eula.extra", "second")])

    monkeypatch.setattr(manifest_module, "read_eula", read_eula)
    m = manifest_0_5(license="", eula="EULA.txt", capabilities=5)
    assert refusals(m, package=RecordingPackage([])) == [
        ("license", "'' is empty (leave the field out to declare no licence)"),
        ("eula", "first"), ("eula.extra", "second"),
        ("capabilities", "5 must be a list of capability tokens")]


@pytest.mark.parametrize("hosts", [[], {}, {"other_host": {}}, {"composeio": {}, "Bad Host": {}},
                                   {"composeio": {}, "code": {}}])
def test_section_validator_is_not_called_unless_the_hosts_object_is_sound(hosts):
    events = []
    m = valid_manifest()
    m["hosts"] = hosts
    fields = [f for f, _ in refusals(m, section_validator=recording_section(events))]
    assert fields and all(f.startswith("hosts") for f in fields)
    assert events == []


def test_section_validator_is_called_even_when_other_fields_are_refused():
    events = []
    m = valid_manifest()
    m["domain"] = "Bad-Domain"
    m["hosts"] = {"composeio": "not an object"}
    assert [f for f, _ in refusals(m, section_validator=recording_section(events))] == ["domain"]
    assert events == [("section", "not an object")]     # passed through as it is


def test_section_refusals_are_prefixed_and_come_last_in_their_order():
    result = [Refusal("", "whole section"), Refusal("a.b", "inner"), Refusal("z", "last")]
    m = valid_manifest()
    m["version"] = "1"
    got = refusals(m, section_validator=recording_section([], result))
    assert got[0][0] == "version"
    assert got[1:] == [("hosts.composeio", "whole section"),
                       ("hosts.composeio.a.b", "inner"), ("hosts.composeio.z", "last")]


def test_an_error_raised_by_the_section_validator_is_not_caught():
    def raising(section):
        raise RuntimeError("section validator failed")

    def yields_then_raises(section):
        yield Refusal("", "one")
        raise RuntimeError("failed part way")

    m = valid_manifest()
    m["version"] = "1"                                  # a refusal is already collected
    with pytest.raises(RuntimeError, match="section validator failed"):
        validate(m, section_validator=raising)
    with pytest.raises(RuntimeError, match="failed part way"):
        validate(m, section_validator=yields_then_raises)


def test_a_section_validator_that_returns_nothing_is_a_type_error():
    with pytest.raises(TypeError, match="'NoneType' object is not iterable"):
        validate(valid_manifest(), section_validator=lambda section: None)


# --------------------------------------------------------------------------- #
# The ui and the installing host's own section.
# --------------------------------------------------------------------------- #
UI = {"port_arg": "--port {port}", "ui_path": "/", "health_path": "/health"}


def accept_all(section):
    return []


def test_host_section_is_compared_with_a_valid_ui_after_its_own_refusals():
    m = manifest_0_5(ui=dict(UI), hosts={
        "composeio": {"port_arg": ["--port", "{port}"], "ui_path": "/app", "health_path": "/up"},
        "other_host": {"ui_path": "/ignored"}})
    got = refusals(m, section_validator=lambda s: [Refusal("own", "from the host")])
    # port_arg agrees by its tokens, so the list form of the same tokens is not refused
    assert [f for f, _ in got] == ["hosts.composeio.own", "hosts.composeio.ui_path",
                                   "hosts.composeio.health_path"]
    assert got[1][1] == ("differs from ui.ui_path (host composeio: '/app', ui: '/'); the core "
                         "ui is the single source, so a host section that repeats ui_path "
                         "must say the same")


def test_host_section_is_not_compared_when_it_is_not_an_object_or_the_ui_is_not_read():
    m = manifest_0_5(ui=dict(UI), hosts={"composeio": ["port_arg"]})
    validate(m, section_validator=accept_all)
    m = manifest_0_5(ui=dict(UI, ui_path="app"), hosts={"composeio": {"ui_path": "/other"}})
    assert [f for f, _ in refusals(m, section_validator=accept_all)] == ["ui.ui_path"]
    # an earlier refusal elsewhere does not switch the comparison off
    m = manifest_0_5(ui=dict(UI), version="1", hosts={"composeio": {"ui_path": "/other"}})
    assert [f for f, _ in refusals(m, section_validator=accept_all)] == [
        "version", "hosts.composeio.ui_path"]


# --------------------------------------------------------------------------- #
# What comes back.
# --------------------------------------------------------------------------- #
GRANT_BEARING = {"type": "object", "properties": {"target_host": {"type": "string"}}}


def test_the_result_holds_the_manifest_itself_unchanged():
    m = valid_manifest()
    before = copy.deepcopy(m)
    result = validate(m)
    assert type(result) is Manifest
    assert result.data is m and m == before
    assert result.advisories == ()


@pytest.mark.parametrize("contract, fields", [
    ("0.1", []), ("0.2", []),
    ("0.3", ["config_schema/properties/target_host"]),
    ("0.4", ["config_schema/properties/target_host"]),
    ("0.5", ["config_schema/properties/target_host"])])
def test_advisories_are_computed_from_contract_0_3(contract, fields):
    m = valid_manifest()
    m.update(contract=contract, config_schema=copy.deepcopy(GRANT_BEARING))
    assert [a.field for a in validate(m).advisories] == fields


def test_advisories_are_not_computed_for_a_refused_manifest(monkeypatch):
    calls = []
    monkeypatch.setattr(manifest_module, "config_advisories",
                        lambda schema: calls.append(schema) or ())
    m = manifest_0_5(config_schema=copy.deepcopy(GRANT_BEARING))
    validate(m)
    assert calls == [m["config_schema"]] and calls[0] is m["config_schema"]
    m["version"] = "1"
    refusals(m)
    assert len(calls) == 1
