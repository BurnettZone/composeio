"""Reading a YAML document with the YAML 1.2 core schema, keeping the 1-based line of every key and list entry.

YAML 1.2 core schema: on, off, yes and no stay strings; only true and false (in three spellings) are booleans; a time
such as 22:00 stays a string (1.1 reads it as a number in base 60); 012 is twelve; there are no timestamps and no
merge keys. A duplicate key, a recursive alias and a key that is not a scalar are refused. PyYAML does the parsing
(its SafeLoader with the 1.1 resolvers replaced by the 1.2 core ones) and is imported only when a document is read: it is
the optional extra composebus[rules], and this is the one file of composebus that imports it.
"""

from __future__ import annotations

import re

from ._base import ProfileError

_CORE = (  # (tag, pattern, first characters), in the order they are tried
    ("null", r"^(?:~|null|Null|NULL|)$", ["~", "n", "N", ""]),
    ("bool", r"^(?:true|True|TRUE|false|False|FALSE)$", list("tTfF")),
    ("int", r"^(?:[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+)$", list("-+0123456789")),
    ("float", r"^(?:[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$",
     list("-+.0123456789")),
)
_loader_class = None


def _core_int(loader, node):
    value = loader.construct_scalar(node)
    if value.startswith("0o"):
        return int(value[2:], 8)
    if value.startswith("0x"):
        return int(value[2:], 16)
    return int(value, 10)


def _core_float(loader, node):
    value = loader.construct_scalar(node).lower()
    return float(value.replace(".inf", "inf").replace(".nan", "nan"))


def _core_bool(loader, node):
    return loader.construct_scalar(node).lower() == "true"


def _core_loader():
    global _loader_class  # noqa: PLW0603 (the class is made once, on the first document read)
    if _loader_class is None:
        try:
            import yaml  # noqa: PLC0415 (only a document read needs it)
        except ImportError as exc:
            raise ImportError("Profile.from_yaml needs PyYAML: pip install composebus[rules] "
                              "(Profile.from_spec takes a parsed document and needs no extra)") from exc

        class CoreLoader(yaml.SafeLoader):
            pass

        CoreLoader.yaml_implicit_resolvers = {}
        for tag, pattern, first in _CORE:
            CoreLoader.add_implicit_resolver(f"tag:yaml.org,2002:{tag}", re.compile(pattern), first)
        for tag, construct in (("int", _core_int), ("float", _core_float), ("bool", _core_bool)):
            CoreLoader.add_constructor(f"tag:yaml.org,2002:{tag}", construct)
        _loader_class = (yaml, CoreLoader)
    return _loader_class


def read(source: str):
    """(data, lines): the document as plain data, and {key path: 1-based line} for every key and list entry."""
    yaml, loader_class = _core_loader()
    loader = loader_class(source)
    try:
        node = loader.get_single_node()
        reader = _Reader(loader, yaml)
        data = None if node is None else reader.convert(node, (), ())
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark or exc.context_mark
        raise ProfileError(f"not a YAML document: {exc.problem}", line=mark.line + 1 if mark else None) from exc
    except yaml.YAMLError as exc:
        raise ProfileError(f"not a YAML document: {exc}") from exc
    finally:
        loader.dispose()
    return data, reader.lines


class _Reader:
    """Turns composed YAML nodes into plain data, noting the line of each key and list entry."""

    def __init__(self, loader, yaml):
        self.loader, self.yaml, self.lines = loader, yaml, {}

    def convert(self, node, path: tuple, above: tuple):
        if any(node is seen for seen in above):
            raise ProfileError("a recursive alias", line=node.start_mark.line + 1)
        if isinstance(node, self.yaml.MappingNode):
            return self._mapping(node, path, above + (node,))
        if isinstance(node, self.yaml.SequenceNode):
            out = []
            for i, item in enumerate(node.value):
                self.lines[path + (i,)] = item.start_mark.line + 1
                out.append(self.convert(item, path + (i,), above + (node,)))
            return out
        return self.loader.construct_object(node, deep=True)

    def _mapping(self, node, path, above):
        out = {}
        for key_node, value_node in node.value:
            if not isinstance(key_node, self.yaml.ScalarNode):
                raise ProfileError("a key is a scalar", line=key_node.start_mark.line + 1)
            key = self.loader.construct_object(key_node)
            if key in out:
                raise ProfileError(f"the key {key!r} is written twice", line=key_node.start_mark.line + 1)
            self.lines[path + (key,)] = key_node.start_mark.line + 1
            out[key] = self.convert(value_node, path + (key,), above)
        return out
