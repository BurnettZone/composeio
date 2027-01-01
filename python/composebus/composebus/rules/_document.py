"""The profile document: its keys, refused whole at the first key the grammar does not know, naming the key and its
line (IF-SPE-PROFILE-DOCUMENT, IF-SPE-FACTS-BLOCK; REQ-SPE-UNKNOWN-KEY-REFUSAL).

The reader builds the same objects a Python program builds (DEC-SPE-ONE-GRAMMAR-TWO-WAYS-IN): there is no second
evaluator. consent: and pause: belong to the remote family home and are refused, boundary-not-built.
"""

from __future__ import annotations

from typing import Any, Mapping

from ._base import Where, check_keys, check_list, check_name
from ._kinds import Cases, Chain, CountWithin
from ._logic import AllOf, AnyOf, CountOf, NoneOf, WorstOf
from ._machine import StateMachine, expand_ladder, expand_latch
from ._profile import Emit, Fact, Override, Profile
from ._timetable import Timetable
from ._yaml import read

_PROFILE_KEYS = ("id", "version", "description", "derive", "modes", "emits", "overrides", "timezone")
_REMOTE_KEYS = ("consent", "pause")
_FACT_KEYS = ("on_unknown", "explain", "reassert")
_EMIT_KEYS = ("namespace", "value", "on", "once_per")
_OVERRIDE_KEYS = ("origin", "allowed", "max_for", "ends")


def _cases(spec, entry, where, name):
    return Cases(name=name, cases=spec, otherwise=entry.get("otherwise", False), _at=where)


def _built(cls):
    return lambda spec, entry, where, name: cls.build(spec, where, name)


_KINDS = {
    "cases": _cases,
    "all_of": _built(AllOf),
    "any_of": _built(AnyOf),
    "none_of": _built(NoneOf),
    "count_of": _built(CountOf),
    "worst_of": _built(WorstOf),
    "state_machine": _built(StateMachine),
    "latch": lambda spec, entry, where, name: expand_latch(spec, where, name),
    "ladder": lambda spec, entry, where, name: expand_ladder(spec, where, name),
    "count_within": _built(CountWithin),
    "timetable": _built(Timetable),
    "chain": _built(Chain),
}


def fact_from_spec(entry: Any, where: Where, name: str) -> Fact:
    """One entry of derive or modes: exactly one rule kind, and on_unknown, explain and reassert."""
    check_name(name, where)
    if not isinstance(entry, dict):
        where.fail("a fact is a mapping with one rule kind")
    check_keys(entry, where, _FACT_KEYS + tuple(_KINDS) + ("otherwise",))   # an unknown or old key, by its own name
    kinds = [key for key in entry if key in _KINDS]
    if not kinds:
        where.fail("a fact has one rule kind: " + ", ".join(_KINDS))
    if len(kinds) > 1:
        where.at(kinds[1]).fail(f"a fact has one rule kind, and this one also has {kinds[0]}")
    kind = kinds[0]
    check_keys(entry, where, _FACT_KEYS + (kind,) + (("otherwise",) if kind == "cases" else ()))
    rule = _KINDS[kind](entry[kind], entry, where.at(kind), name)
    options = {key: entry[key] for key in _FACT_KEYS if key in entry}
    return Fact(name=name, rule=rule, _at=where, **options)


def _facts(spec: Any, where: Where) -> list[Fact]:
    if not isinstance(spec, dict):
        where.fail("a mapping of fact names is needed here")
    return [fact_from_spec(entry, where.at(name), name) for name, entry in spec.items()]


def _emits(spec: Any, where: Where) -> list[Emit]:
    emits = []
    for i, entry in enumerate(check_list(spec, where, empty_ok=True)):
        check_keys(entry, where.at(i), _EMIT_KEYS, ("namespace", "on"))
        emits.append(Emit(_at=where.at(i), **entry))
    return emits


def _overrides(spec: Any, where: Where) -> list[Override]:
    """overrides: {<fact>: {origin, allowed, max_for, ends}} or, for more than one origin class, a list of them."""
    if not isinstance(spec, dict):
        where.fail("a mapping of fact names is needed here")
    found = []
    for name, entries in spec.items():
        at = where.at(name)
        listed = entries if isinstance(entries, list) else [entries]
        for i, entry in enumerate(listed):
            here = at.at(i) if isinstance(entries, list) else at
            check_keys(entry, here, _OVERRIDE_KEYS, ("origin", "allowed", "max_for"))
            found.append(Override(fact=check_name(name, at), _at=here, **entry))
    return found


def profile_from_document(document: Any, lines: Mapping) -> Profile:
    root = Where((), dict(lines))
    check_keys(document, root, ("state_profile",), ("state_profile",))
    where = root.at("state_profile")
    spec = document["state_profile"]
    check_keys(spec, where, _PROFILE_KEYS + _REMOTE_KEYS, ("id", "version"))
    for key in _REMOTE_KEYS:
        if key in spec:
            where.at(key).fail(f"boundary-not-built: {key} belongs to the site-boundary contract")
    description = spec.get("description", "")
    if not isinstance(description, str):
        where.at("description").fail("a description is text")
    return Profile(id=spec["id"], version=spec["version"], description=description,
                   derive=_facts(spec.get("derive", {}), where.at("derive")),
                   modes=_facts(spec.get("modes", {}), where.at("modes")),
                   emits=_emits(spec.get("emits", []), where.at("emits")),
                   overrides=_overrides(spec.get("overrides", {}), where.at("overrides")),
                   timezone=spec.get("timezone"), _at=where)


def profile_from_yaml(source: str) -> Profile:
    if not isinstance(source, str):
        raise TypeError("Profile.from_yaml takes the text of a document")
    data, lines = read(source)
    return profile_from_document(data, lines)
