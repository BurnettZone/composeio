"""BusStorageScenes asks for the default scene only after a 404 for the board's own scene.

The board's own firmware does the same (cyd/src/config_fetch.cpp, rules in cyd/src/config_fallback.h): a missing own file (404)
goes on to the default file; any other failure (another status, no answer) gives nothing and the default is not asked.
The store is faked at urlopen: no network.
"""
from __future__ import annotations

import sys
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
    status = 200

    def __init__(self, body: bytes):
        self._b = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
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
