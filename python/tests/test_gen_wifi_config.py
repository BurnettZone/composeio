"""cyd/tools/gen_wifi_config.py writes the git-ignored login header and tells nothing of its values.

Every login here is made up.  No hardware, no network.  What is proven:
  * a good settings file gives the four defines, the file is private (0600), the output names macros only;
  * a missing, empty, repeated or control-character key is refused BY NAME, and nothing is written;
  * no value appears on stdout or stderr, on success or on any refusal;
  * a path git does not ignore is refused; a file the tool did not write is not replaced without --force;
  * the settings path is an argument: there is no default settings file.
"""
from __future__ import annotations

import importlib.util
import os
import stat
import subprocess
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[2] / "cyd" / "tools" / "gen_wifi_config.py"

SSID = "sentinel-net-qq"
PASS = "sentinel-pass-zz-9"
STORE = "http://192.0.2.10:8420"
BROKER = "mqtt://192.0.2.11:1883"
VALUES = (SSID, PASS, STORE, BROKER, "192.0.2.10", "sentinel")


def _load():
    spec = importlib.util.spec_from_file_location("gen_wifi_config_under_test", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def tool():
    return _load()


@pytest.fixture
def work(tmp_path):
    """A throw-away git repository that ignores wifi_config.h."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("wifi_config.h\n")
    return tmp_path


def _settings(path: Path, **override):
    lines = {"wifi_ssid": SSID, "wifi_password": PASS, "bus_storage_url": STORE, "mqtt_broker_uri": BROKER}
    lines.update(override)
    path.write_text("# made-up values\n" + "".join(f"{k}: {v}\n" for k, v in lines.items() if v is not None))
    return path


def _run(tool, settings, out, *extra):
    return tool.main([str(settings), "--out", str(out), *extra])


def _no_value_printed(capsys):
    seen = capsys.readouterr()
    text = seen.out + seen.err
    assert not [v for v in VALUES if v in text], "a value was printed"
    return text


def test_good_file_writes_four_defines_privately(tool, work, capsys):
    out = work / "wifi_config.h"
    assert _run(tool, _settings(work / "s.yaml"), out) == 0
    body = out.read_text()
    assert body.splitlines()[0] == tool.MARKER and "#pragma once" in body
    for macro, value in (("WIFI_SSID", SSID), ("WIFI_PASS", PASS), ("BUS_STORAGE_URL", STORE), ("MQTT_BROKER_URI", BROKER)):
        assert f'#define {macro} "{value}"' in body
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    text = _no_value_printed(capsys)
    assert "WIFI_SSID" in text and "MQTT_BROKER_URI" in text


@pytest.mark.parametrize("key", ["wifi_ssid", "wifi_password", "bus_storage_url", "mqtt_broker_uri"])
def test_missing_key_is_refused_by_name(tool, work, capsys, key):
    out = work / "wifi_config.h"
    assert _run(tool, _settings(work / "s.yaml", **{key: None}), out) == 2
    assert not out.exists()
    assert f"'{key}'" in _no_value_printed(capsys)


@pytest.mark.parametrize("key", ["wifi_ssid", "wifi_password", "bus_storage_url", "mqtt_broker_uri"])
def test_empty_key_is_refused_by_name(tool, work, capsys, key):
    out = work / "wifi_config.h"
    assert _run(tool, _settings(work / "s.yaml", **{key: '""'}), out) == 2
    assert not out.exists()
    assert f"'{key}'" in _no_value_printed(capsys)


def test_repeated_key_and_control_character_are_refused(tool, work, capsys):
    out = work / "wifi_config.h"
    s = _settings(work / "s.yaml")
    s.write_text(s.read_text() + "wifi_ssid: another-sentinel\n")
    assert _run(tool, s, out) == 2 and not out.exists()
    assert "'wifi_ssid'" in _no_value_printed(capsys)
    bad = _settings(work / "t.yaml", wifi_password="sentinel\x07pass")
    assert _run(tool, bad, out) == 2 and not out.exists()
    assert "'wifi_password'" in _no_value_printed(capsys)


def test_a_repeated_line_is_named_by_its_number_and_no_text_of_it_is_printed(tool, work, capsys):
    out = work / "wifi_config.h"
    cases = {
        "an unknown key": "stray-qq-key: first-zz\nstray-qq-key: second-zz\n",
        "two bare addresses": "https://host-qq.example/a\nhttps://host-qq.example/b\n",
        "a known key": "wifi_ssid: another-zz\n",
    }
    for n, (name, extra) in enumerate(cases.items()):
        s = _settings(work / f"s{n}.yaml")
        s.write_text(s.read_text() + extra)
        assert _run(tool, s, out) == 2 and not out.exists(), name
        text = _no_value_printed(capsys)
        assert f"line {len(s.read_text().splitlines())}" in text, (name, text)     # the repeating line is the last one
        assert not [w for w in ("stray", "https", "host-qq", "-zz") if w in text], (name, text)
        assert ("'wifi_ssid'" in text) == (name == "a known key"), (name, text)     # a key is named only when it is a known one


def test_no_value_is_printed_when_the_file_is_unreadable_or_the_path_is_not_ignored(tool, work, capsys):
    assert _run(tool, work / "none.yaml", work / "wifi_config.h") == 2
    _no_value_printed(capsys)
    elsewhere = work / "other.h"                              # not matched by .gitignore
    assert _run(tool, _settings(work / "s.yaml"), elsewhere) == 2 and not elsewhere.exists()
    assert "not ignored" in _no_value_printed(capsys)


def test_outside_any_repository_is_refused(tool, tmp_path, capsys):
    out = tmp_path / "wifi_config.h"                          # no git repository here at all
    assert _run(tool, _settings(tmp_path / "s.yaml"), out) == 2 and not out.exists()
    assert "not ignored" in _no_value_printed(capsys)


def test_foreign_file_is_kept_unless_forced(tool, work, capsys):
    out = work / "wifi_config.h"
    out.write_text("// hand written\n#define WIFI_SSID \"mine\"\n")
    before = out.read_bytes()
    assert _run(tool, _settings(work / "s.yaml"), out) == 2
    assert out.read_bytes() == before
    assert "--force" in _no_value_printed(capsys)
    assert _run(tool, work / "s.yaml", out, "--force") == 0
    assert tool.MARKER in out.read_text()


def test_own_file_is_replaced_without_force(tool, work):
    out = work / "wifi_config.h"
    assert _run(tool, _settings(work / "s.yaml"), out) == 0
    assert _run(tool, _settings(work / "t.yaml", wifi_ssid="sentinel-net-two"), out) == 0
    assert "sentinel-net-two" in out.read_text()


def test_other_key_names_and_quotes(tool, work):
    out = work / "wifi_config.h"
    s = _settings(work / "s.yaml", guest_password="'sentinel \"q\" back\\slash'")
    assert _run(tool, s, out, "--key", "WIFI_PASS=guest_password") == 0
    assert r'#define WIFI_PASS "sentinel \"q\" back\\slash"' in out.read_text()
    assert tool.main([str(s), "--out", str(out), "--key", "NOT_A_MACRO=x"]) == 2


def test_the_settings_path_is_required(tool):
    with pytest.raises(SystemExit) as stop:
        tool.main([])
    assert stop.value.code == 2


def test_script_runs_as_a_program_and_prints_names_only(work):
    out = work / "wifi_config.h"
    done = subprocess.run(["python3", "-I", str(TOOL), str(_settings(work / "s.yaml")), "--out", str(out)],
                          capture_output=True, text=True)
    assert done.returncode == 0 and "wifi_config.h" in done.stdout
    assert not [v for v in VALUES if v in done.stdout + done.stderr]
    assert os.path.isfile(out)
