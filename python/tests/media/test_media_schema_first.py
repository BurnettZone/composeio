"""The description's schema is checked before its keys, and after the text as a whole.

A description of another version may add keys or drop them. Once the text is read (UTF-8, size, JSON,
no duplicate key, an object, compact JSON within the limit), it is refused for what it is, a version
this code does not read (rule ``schema``), and not for a key it has or lacks. A text that fails one of
those checks is refused for that, whatever its schema says.
"""
from __future__ import annotations

import json

import pytest

from composeio.media import MediaDescriptor, MediaDescriptorError, SCHEMA

from .test_media_description import golden


def _refusal(obj) -> MediaDescriptorError:
    with pytest.raises(MediaDescriptorError) as info:
        MediaDescriptor.parse(obj)
    return info.value


def test_another_version_with_a_new_key_is_refused_for_its_schema():
    d = golden()
    d["schema"] = "composeio.media/2"
    d["codec_hint"] = "x"
    err = _refusal(d)
    assert (err.field, err.rule) == ("schema", "schema")
    assert "composeio.media/1" in str(err) and "composeio.media/2" in str(err)


def test_another_version_without_updated_at_is_refused_for_its_schema():
    d = golden()
    d["schema"] = "composeio.media/2"
    del d["updated_at"]
    err = _refusal(d)
    assert (err.field, err.rule) == ("schema", "schema")


def test_a_schema_that_is_not_text_is_refused_for_its_schema():
    d = golden()
    d["schema"] = ["composeio.media/1"]
    d["codec_hint"] = "x"
    assert (_refusal(d).field, _refusal(d).rule) == ("schema", "schema")


def test_another_version_that_is_too_big_or_has_a_duplicate_key_is_refused_for_that():
    d = golden()
    d["schema"] = "composeio.media/2"
    d["note"] = "x" * 5000
    assert (_refusal(d).field, _refusal(d).rule) == ("description", "size")
    assert (_refusal(json.dumps(d)).field, _refusal(json.dumps(d)).rule) == ("description", "size")
    twice = '{"schema": "composeio.media/2", "schema": "composeio.media/2", "live": true}'
    assert _refusal(twice).rule == "duplicate-key"
    assert _refusal(b'{"schema": "composeio.media/2", "x": "\xff"}').rule == "utf-8"
    assert _refusal('{"schema": "composeio.media/2",').rule == "json"
    assert _refusal(json.dumps(golden() | {"schema": "composeio.media/2"})).rule == "schema"   # the control


def test_a_missing_schema_is_still_a_missing_key():
    d = golden()
    del d["schema"]
    err = _refusal(d)
    assert (err.field, err.rule) == ("description", "missing-key")


def test_control_this_version_with_an_unknown_key_is_an_unknown_key():
    d = golden()
    assert d["schema"] == SCHEMA
    d["codec_hint"] = "x"
    err = _refusal(d)
    assert (err.field, err.rule) == ("description", "unknown-key")


def test_control_this_version_without_updated_at_is_a_missing_key():
    d = golden()
    del d["updated_at"]
    assert _refusal(d).rule == "missing-key"


def test_the_reader_logs_the_version_it_does_not_read(caplog):
    import logging

    from composebus.bus import ComposeIOBus
    from composebus.namespace import Scope
    from composeio.media import DescriptionReader

    bus = ComposeIOBus(bus_id="mltest-schema-first")
    ns = "mltest/camera/feed/porch/stream"
    bus.register_namespace(ns, "json", scope=Scope.LOCAL)
    reader = DescriptionReader(bus, ns)
    d = golden()
    d["schema"] = "composeio.media/2"
    del d["updated_at"]
    with caplog.at_level(logging.WARNING, logger="composeio.media"):
        bus.publish_state(ns, d)
    lines = [r.getMessage() for r in caplog.records
             if r.name == "composeio.media" and "refused" in r.getMessage()]
    assert len(lines) == 1 and "composeio.media/2" in lines[0] and "schema" in lines[0]
    assert reader.descriptor is None
    reader.close()
