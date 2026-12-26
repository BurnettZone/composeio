"""BusStorageScenes asks for the default scene only after a 404 for the board's own scene.

The board's own firmware does the same (cyd/src/config_fetch.cpp, rules in cyd/src/config_fallback.h): a missing own file (404)
goes on to the default file; any other failure (another status, no answer) gives nothing and the default is not asked.
The store is faked at urlopen: no network.
"""
from __future__ import annotations

import sys
from http.client import BadStatusLine, IncompleteRead, LineTooLong
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

_REPO = Path(__file__).resolve().parents[2]
for _p in (_REPO / "python", _REPO / "services"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from uart_mqtt_bridge import config_server  # noqa: E402

OWN = "displays/dev-1.compose.yaml"
DEF = "displays/default.compose.yaml"


class _Resp:
    def __init__(self, body: bytes, status: int = 200, read_raises: Exception | None = None):
        self._b = body
        self.status = status
        self._raises = read_raises

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        if self._raises is not None:
            raise self._raises
        return self._b


def _store(monkeypatch, answers):
    """answers: path -> bytes (200), int (HTTP status), or an Exception to raise.  Returns the list of paths asked."""
    asked = []

    def fake_urlopen(url, timeout=None):
        path = url.split("/api/v1/assets/", 1)[1]
        asked.append(path)
        a = answers.get(path, 404)
        if isinstance(a, bytes):
            return _Resp(a)
        if isinstance(a, _Resp):
            return a
        if isinstance(a, Exception):
            raise a
        raise HTTPError(url, a, "x", None, None)

    monkeypatch.setattr(config_server, "urlopen", fake_urlopen)
    return asked


def _fetch():
    return config_server.BusStorageScenes("http://192.0.2.10:8420")("dev-1")


def test_own_scene_is_served_and_default_not_asked(monkeypatch):
    asked = _store(monkeypatch, {OWN: b"own", DEF: b"default"})
    assert _fetch() == b"own"
    assert asked == [OWN]


def test_own_404_goes_on_to_the_default(monkeypatch):
    asked = _store(monkeypatch, {OWN: 404, DEF: b"default"})
    assert _fetch() == b"default"
    assert asked == [OWN, DEF]


@pytest.mark.parametrize("failure", [500, 403, 410, 503, URLError("no route"), OSError("reset")])
def test_any_other_failure_of_the_own_file_does_not_ask_the_default(monkeypatch, failure):
    asked = _store(monkeypatch, {OWN: failure, DEF: b"default"})
    assert _fetch() is None
    assert asked == [OWN]


@pytest.mark.parametrize("failure", [404, 500, URLError("no route")])
def test_a_failed_default_gives_nothing(monkeypatch, failure):
    asked = _store(monkeypatch, {OWN: 404, DEF: failure})
    assert _fetch() is None
    assert asked == [OWN, DEF]


# A 200 whose body cannot be read is a failed fetch, not "missing" and not an exception that escapes: the default file
# is not asked (the board's own read error on a 200 does the same, native_config_fetch).
_UNREADABLE = [IncompleteRead(b"par", 40), BadStatusLine("not http"), LineTooLong("header line"), OSError("reset"),
               ConnectionResetError("reset")]


@pytest.mark.parametrize("error", _UNREADABLE, ids=lambda e: type(e).__name__)
def test_an_unreadable_200_for_the_own_file_is_a_failed_fetch(monkeypatch, caplog, error):
    asked = _store(monkeypatch, {OWN: _Resp(b"", read_raises=error), DEF: b"default"})
    with caplog.at_level("WARNING", logger="uart_mqtt_bridge.config"):
        assert _fetch() is None
    assert asked == [OWN]
    assert any("could not be read" in r.getMessage() or "UNREACHABLE" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("error", _UNREADABLE, ids=lambda e: type(e).__name__)
def test_an_unreadable_200_for_the_default_file_gives_nothing(monkeypatch, error):
    asked = _store(monkeypatch, {OWN: 404, DEF: _Resp(b"", read_raises=error)})
    assert _fetch() is None
    assert asked == [OWN, DEF]


@pytest.mark.parametrize("error", [IncompleteRead(b"", 10), BadStatusLine("x")], ids=lambda e: type(e).__name__)
def test_an_answer_that_is_not_http_is_a_failed_fetch(monkeypatch, error):
    asked = _store(monkeypatch, {OWN: error, DEF: b"default"})
    assert _fetch() is None
    assert asked == [OWN]


# Only a 200 with a body is a scene.  Another success status (201, 202, 204, 206 ...) is a failed fetch: the board's
# http_fetch refuses it the same way (any status but 200), so the default file is not asked.
_OTHER_SUCCESS = [201, 202, 203, 204, 205, 206, 207]


@pytest.mark.parametrize("status", _OTHER_SUCCESS)
def test_a_success_status_other_than_200_is_not_a_scene_and_not_missing(monkeypatch, status):
    asked = _store(monkeypatch, {OWN: _Resp(b"type: app\n", status=status), DEF: b"default"})
    assert _fetch() is None
    assert asked == [OWN]


@pytest.mark.parametrize("status", _OTHER_SUCCESS)
def test_a_success_status_other_than_200_for_the_default_gives_nothing(monkeypatch, status):
    asked = _store(monkeypatch, {OWN: 404, DEF: _Resp(b"type: app\n", status=status)})
    assert _fetch() is None
    assert asked == [OWN, DEF]


def test_a_200_with_a_body_is_a_scene(monkeypatch):
    asked = _store(monkeypatch, {OWN: _Resp(b"type: app\n", status=200), DEF: b"default"})
    assert _fetch() == b"type: app\n"
    assert asked == [OWN]
