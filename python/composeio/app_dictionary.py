"""The command dictionary of a ComposeApp: its records, its checks and what it derives.

[SPEC:CXC-AGENT-DOOR] (spec 103, build step 1). A ComposeApp MAY declare commands
(`ComposeApp.command`); this module holds everything about a declaration that needs no bus:

* the records `ArgSpec` and `CommandSpec` and the one error, `DictionaryError`;
* the checks of a declaration ([REQ-DOOR-DICT-DECLARATION], [REQ-DOOR-DICT-VIEWS]), as
  functions that RETURN findings, so `command()`, `start()` and the conformance check
  (`composeio.app_conformance`) run the same code and cannot disagree;
* what ONE declaration derives: the agent line, the announced entry and its digest
  ([SCHEMA-DOOR-DICTIONARY-ANNOUNCE]). The author writes none of them by hand;
* the check of a tell's value against its declaration ([REQ-DOOR-TELL-NAMESPACE]).

The caps D-09 and D-10 of the spec (human text, commands per app, args per command) are not
applied: the one cap on a declaration is the agent line, D-08.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from typing import Any

#: D-08: the most characters of a derived agent line.
AGENT_LINE_MAX = 160
#: D-11: the most bytes of the announced entry, as UTF-8 JSON.
ANNOUNCE_MAX_BYTES = 65536
#: The version of the announced entry; a reader refuses another.
DICT_VERSION = 1

KINDS = ("tell", "ask")
ARG_TYPES = ("int", "float", "str", "bool", "enum")
#: The closed reasons of a `refused` event ([REQ-DOOR-DICT-CALLER-POLICY]).
REFUSED_REASONS = ("not-agent-callable", "bad-args", "app-stopping")
#: The codes a declaration check can give, then those only the conformance check gives.
DECLARATION_CODES = ("bad-command", "duplicate-command", "missing-view", "bad-arg",
                     "bad-topic", "agent-line-too-long", "announce-too-large")
APP_CODES = ("no-handler", "verb-too-long", "duplicate-verb", "ask-without-host")

NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")
VERB = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_TOPIC_PART = re.compile(r"[A-Za-z0-9_.:-]+")
_NO_DEFAULT = object()
_AGENT_SEPARATOR = " — "


class DictionaryError(ValueError):
    """A declaration that breaks a rule: `code`, the command's name and the rule's text.
    `commands` lists every command named, which is more than one only for `no-handler`."""

    def __init__(self, code: str, command: str, text: str, commands: tuple[str, ...] = ()):
        self.code, self.command, self.text = code, command, text
        self.commands = commands or (command,)
        super().__init__(f"{code}: {command}: {text}")


@dataclass(frozen=True)
class ArgSpec:
    """One typed argument of a command. `required` defaults to true; a `default` makes the
    arg optional. `min`/`max` are for int and float, `max_len` for str, `values` for enum."""

    name: str
    type: str
    human: str = ""
    required: bool | None = None
    default: Any = _NO_DEFAULT
    min: float | None = None
    max: float | None = None
    max_len: int | None = None
    values: tuple = ()

    def __post_init__(self):
        if isinstance(self.values, list):
            object.__setattr__(self, "values", tuple(self.values))

    @property
    def has_default(self) -> bool:
        return self.default is not _NO_DEFAULT

    @property
    def is_required(self) -> bool:
        return self.required is not False and not self.has_default


@dataclass(frozen=True)
class CommandSpec:
    """One declared command, as `command()` made it: `topic` for a tell, `verb` for an ask."""

    name: str
    kind: str
    human: str
    agent: str
    args: tuple = ()
    agent_callable: bool = True
    topic: str | None = None
    verb: str | None = None
    line: str = field(default="", compare=False)


def finding(code: str, command: str, text: str) -> dict:
    """One finding of a check, in the shape the conformance check reports."""
    return {"code": code, "command": command, "text": text}


# --------------------------------------------------------------------------------------- #
# The agent line ([REQ-DOOR-DICT-VIEWS]): derived, never written.
# --------------------------------------------------------------------------------------- #
def _num(value) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, int):
        return str(value)
    text = repr(float(value))
    return text[:-2] if text.endswith(".0") else text


def _shape(arg: ArgSpec) -> str:
    if arg.type == "enum":
        return "|".join(str(v) for v in arg.values)
    if arg.type in ("int", "float") and (arg.min is not None or arg.max is not None):
        low = "" if arg.min is None else _num(arg.min)
        high = "" if arg.max is None else _num(arg.max)
        return f"{arg.type}[{low}..{high}]"
    if arg.type == "str" and arg.max_len is not None:
        return f"str[..{arg.max_len}]"
    return arg.type


def _default_text(arg: ArgSpec) -> str:
    if arg.type in ("str",):
        return json.dumps(arg.default, ensure_ascii=False)
    if arg.type == "enum":
        return str(arg.default)
    return _num(arg.default)


def arg_signature(arg: ArgSpec) -> str:
    """`<arg>:<shape>`, `<arg>:<shape>=<default>`, or `<arg>?:<shape>` when optional."""
    mark = "?" if not arg.is_required and not arg.has_default else ""
    tail = f"={_default_text(arg)}" if arg.has_default else ""
    return f"{arg.name}{mark}:{_shape(arg)}{tail}"


def agent_line(name: str, args, agent: str) -> str:
    """`<name>(<args>) — <agent phrase>`, one line per command."""
    return f"{name}({', '.join(arg_signature(a) for a in args)}){_AGENT_SEPARATOR}{agent}"


# --------------------------------------------------------------------------------------- #
# The checks of one argument ([REQ-DOOR-DICT-DECLARATION]): each returns a rule's text or "".
# --------------------------------------------------------------------------------------- #
def _is_number(value, kind: str) -> bool:
    if isinstance(value, bool):
        return False
    return isinstance(value, int) if kind == "int" else isinstance(value, (int, float))


def _bounds_rule(arg: ArgSpec) -> str:
    bounds = [b for b in (arg.min, arg.max) if b is not None]
    if bounds and arg.type not in ("int", "float"):
        return f"min and max are for int and float, not {arg.type}"
    if any(not _is_number(b, arg.type) for b in bounds):
        return f"min and max of an {arg.type} are numbers of that type"
    if len(bounds) == 2 and arg.min > arg.max:
        return f"min {arg.min} is above max {arg.max}"
    return ""


def _length_rule(arg: ArgSpec) -> str:
    if arg.max_len is None:
        return ""
    if arg.type != "str":
        return f"max_len is for str, not {arg.type}"
    if isinstance(arg.max_len, bool) or not isinstance(arg.max_len, int) or arg.max_len < 1:
        return "max_len is a whole number of 1 or more"
    return ""


def _values_rule(arg: ArgSpec) -> str:
    if arg.type != "enum":
        return f"values are for enum, not {arg.type}" if arg.values else ""
    values = list(arg.values)
    if not values or any(not isinstance(v, str) or not v for v in values):
        return "an enum has a non-empty list of non-empty string values"
    if len(set(values)) != len(values):
        return "the values of an enum are unique"
    return ""


def value_rule(arg: ArgSpec, value) -> str:
    """Why `value` is not a value of `arg` ("" when it is): type, range, values, length."""
    if arg.type == "enum":
        return "" if value in arg.values else f"{value!r} is not one of {list(arg.values)}"
    if arg.type == "bool":
        return "" if isinstance(value, bool) else f"{value!r} is not a bool"
    if arg.type == "str":
        if not isinstance(value, str):
            return f"{value!r} is not a str"
        too_long = arg.max_len is not None and len(value) > arg.max_len
        return f"{len(value)} characters, more than max_len {arg.max_len}" if too_long else ""
    if not _is_number(value, arg.type):
        return f"{value!r} is not an {arg.type}"
    if (arg.min is not None and value < arg.min) or (arg.max is not None and value > arg.max):
        return f"{value!r} is outside [{arg.min}..{arg.max}]"
    return ""


def _default_rule(arg: ArgSpec) -> str:
    if arg.required is not None and not isinstance(arg.required, bool):
        return "required is a bool"
    if not arg.has_default:
        return ""
    if arg.required is True:
        return "a required arg has no default"
    why = value_rule(arg, arg.default)
    return f"the default breaks its own rule: {why}" if why else ""


def arg_rule(arg: ArgSpec) -> str:
    """The first rule `arg` breaks, as text; "" when it breaks none."""
    if not isinstance(arg.name, str) or not NAME.fullmatch(arg.name):
        return f"the name {arg.name!r} does not match [a-z][a-z0-9_]{{0,31}}"
    if arg.type not in ARG_TYPES:
        return f"the type {arg.type!r} is not one of {list(ARG_TYPES)}"
    for rule in (_bounds_rule, _length_rule, _values_rule, _default_rule):
        why = rule(arg)
        if why:
            return why
    return ""


# --------------------------------------------------------------------------------------- #
# The checks of one command: findings, in the order `command()` refuses them.
# --------------------------------------------------------------------------------------- #
def topic_rule(topic) -> str:
    """Why `topic` is not safe as a topic ("" when it is): no wildcard, no empty level."""
    if not isinstance(topic, str) or not topic:
        return "a topic is a non-empty string"
    if any(not _TOPIC_PART.fullmatch(part) for part in topic.split("/")):
        return f"{topic!r} has an empty level or a character outside [A-Za-z0-9_.:-] (no wildcard)"
    return ""


def _command_rule(spec: CommandSpec) -> str:
    if not isinstance(spec.name, str) or not NAME.fullmatch(spec.name):
        return f"the name {spec.name!r} does not match [a-z][a-z0-9_]{{0,31}}"
    if spec.kind not in KINDS:
        return f"the kind {spec.kind!r} is not tell or ask"
    if not isinstance(spec.agent_callable, bool):
        return "agent_callable is a bool"
    if spec.verb is not None and not isinstance(spec.verb, str):
        return "the verb is a string"
    if any(not isinstance(a, ArgSpec) for a in spec.args):
        return "every arg is an ArgSpec"
    return ""


def _view_rule(spec: CommandSpec) -> str:
    for label, text in (("human", spec.human), ("agent", spec.agent)):
        if not isinstance(text, str) or not text.strip():
            return f"the {label} text is empty"
    if "\n" in spec.agent or "\r" in spec.agent:
        return "the agent text is one line"
    missing = [a.name for a in spec.args if not isinstance(a.human, str) or not a.human.strip()]
    return f"the human text of arg {missing[0]!r} is empty" if missing else ""


def _args_rule(spec: CommandSpec) -> str:
    names = [a.name for a in spec.args]
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        return f"the arg {twice[0]!r} is declared twice"
    for arg in spec.args:
        why = arg_rule(arg)
        if why:
            return f"arg {arg.name!r}: {why}"
    return ""


def _line_rule(spec: CommandSpec) -> str:
    line = agent_line(spec.name, spec.args, spec.agent)
    if len(line) > AGENT_LINE_MAX:
        return f"the agent line is {len(line)} characters, over the cap {AGENT_LINE_MAX}: {line}"
    return ""


def command_findings(spec: CommandSpec, taken) -> list[dict]:
    """The findings of one declaration, the first being what `command()` refuses with.
    `taken` holds the names of the commands declared before it."""
    why = _command_rule(spec)
    if why:
        return [finding("bad-command", str(spec.name), why)]
    out = []
    if spec.name in taken:
        out.append(finding("duplicate-command", spec.name, "the name is declared twice in the app"))
    checks = (("missing-view", _view_rule), ("bad-arg", _args_rule),
              ("bad-topic", lambda s: topic_rule(s.topic) if s.kind == "tell" else ""),
              ("agent-line-too-long", _line_rule))
    for code, rule in checks:
        why = rule(spec)
        if why:
            out.append(finding(code, spec.name, why))
    return out


# --------------------------------------------------------------------------------------- #
# The announced entry ([SCHEMA-DOOR-DICTIONARY-ANNOUNCE]).
# --------------------------------------------------------------------------------------- #
def _arg_entry(arg: ArgSpec) -> dict:
    out: dict[str, Any] = {"name": arg.name, "type": arg.type, "required": arg.is_required}
    if arg.has_default:
        out["default"] = arg.default
    for key in ("min", "max", "max_len"):
        if getattr(arg, key) is not None:
            out[key] = getattr(arg, key)
    if arg.type == "enum":
        out["values"] = list(arg.values)
    out["human"] = arg.human
    return out


def command_entry(spec: CommandSpec) -> dict:
    """`{name, kind, topic or verb, agent_callable, line, human, args}` of one command."""
    out: dict[str, Any] = {"name": spec.name, "kind": spec.kind}
    if spec.kind == "tell":
        out["topic"] = spec.topic
    else:
        out["verb"] = spec.verb
    out.update(agent_callable=spec.agent_callable, line=spec.line, human=spec.human,
               args=[_arg_entry(a) for a in spec.args])
    return out


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def digest(commands: list) -> str:
    """The first 16 hex characters of the SHA-256 of the canonical JSON of `commands`."""
    return hashlib.sha256(canonical(commands)).hexdigest()[:16]


def announce_payload(app_id: str, bus_id: str, revision: int, specs, gone: bool = False) -> dict:
    commands = [] if gone else [command_entry(s) for s in specs]
    return {"v": DICT_VERSION, "app": app_id, "bus_id": bus_id, "revision": revision,
            "digest": digest(commands), "gone": gone, "commands": commands}


def announce_findings(payload: dict) -> list[dict]:
    size = len(canonical(payload))
    if size <= ANNOUNCE_MAX_BYTES:
        return []
    return [finding("announce-too-large", payload["app"],
                    f"the announced entry is {size} bytes, over {ANNOUNCE_MAX_BYTES}")]


def verb_findings(specs, app_id: str) -> list[dict]:
    """`verb-too-long` and `duplicate-verb` of the asks (REQ-DOOR-ASK-BINDING's derived verb)."""
    out, seen = [], {}
    for spec in (s for s in specs if s.kind == "ask"):
        if not VERB.fullmatch(spec.verb or ""):
            out.append(finding("verb-too-long", spec.name,
                               f"the verb {spec.verb!r} is over 32 characters or not [a-z][a-z0-9_-]"))
        if spec.verb in seen:
            out.append(finding("duplicate-verb", spec.name, f"the verb {spec.verb!r} is also {seen[spec.verb]!r}'s"))
        seen.setdefault(spec.verb, spec.name)
    return out


def make_spec(place: tuple, name, args, kind, fields: dict) -> CommandSpec:
    """The CommandSpec of one `command()` call: `place` is (the app's root, the app id),
    `fields` the views and the options. Its topic or verb is resolved, its line derived."""
    root, app_id = place
    options = dict(fields)
    human, agent = options.pop("human"), options.pop("agent")
    unknown = sorted(set(options) - {"agent_callable", "namespace", "verb"})
    if unknown:
        raise TypeError(f"command() got unexpected keyword argument(s) {unknown}")
    spec = CommandSpec(name=name, kind=kind, human=human, agent=agent, args=tuple(args or ()),
                       agent_callable=options.get("agent_callable", True))
    if kind == "tell":
        spec = replace(spec, topic=options.get("namespace") or f"{root}/cmd/{name}")
    elif kind == "ask":
        spec = replace(spec, verb=options.get("verb") or f"{app_id}_{name}")
    if not _command_rule(spec) and not _args_rule(spec):
        spec = replace(spec, line=agent_line(spec.name, spec.args, spec.agent))
    return spec


# --------------------------------------------------------------------------------------- #
# A tell's value against its declaration ([REQ-DOOR-TELL-NAMESPACE]).
# --------------------------------------------------------------------------------------- #
def check_args(spec: CommandSpec, value) -> tuple[dict | None, str]:
    """(the args checked, with defaults filled, "") or (None, why they are refused)."""
    if not isinstance(value, dict):
        return None, "the value of a tell is a JSON object of its args"
    known = {a.name: a for a in spec.args}
    unknown = sorted(k for k in value if k not in known)
    if unknown:
        return None, f"unknown arg(s) {unknown}"
    out = {}
    for arg in spec.args:
        if arg.name not in value:
            if arg.is_required:
                return None, f"the required arg {arg.name!r} is missing"
            if arg.has_default:
                out[arg.name] = arg.default
            continue
        why = value_rule(arg, value[arg.name])
        if why:
            return None, f"arg {arg.name!r}: {why}"
        given = value[arg.name]
        out[arg.name] = float(given) if arg.type == "float" else given
    return out, ""
