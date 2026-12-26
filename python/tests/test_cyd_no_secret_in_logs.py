"""No Wi-Fi network name or password reaches a log or print call in the engine or the firmware projects.

The check is cyd/tools/check_no_secret_in_logs.py (it reads the C and C++ as tokens, not as text).  This test is what runs it:
the real tree must come out clean (exit 0), and each planted leak under fixtures/cyd_secret_logs must come out as a failure
(exit 1) for the reason it was planted, so the check cannot slip back into reporting "ok" on everything.  The fixtures hold
made-up names only; none of them reads a real login.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
TOOL = REPO / "cyd" / "tools" / "check_no_secret_in_logs.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "cyd_secret_logs"


def run_check(root: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-I", str(TOOL), str(root)], capture_output=True, text=True, timeout=120)


# fixture, text the failure line must carry.  The first eight are the leaks a review planted against the first version of the check
# (all of which it passed); the rest are the other shapes the check promises to catch.  leak9 and leak10 are the two ways the
# second version was got around (a tag made with #define, a quieting call in #if 0); leak11 to leak15 are the later forms: any
# object's .ssid and ->ssid, the Arduino log_i, USBSerial, and a .ino file.  leak16 to leak18 are the three forms the third version
# did not name: TAG[] = "wifi", esp_log_level_set("*", ...) and a print call on an object that has no "Serial" in its name.
LEAKS = [
    ("leak1_semicolon_in_format", "ESP_LOGI() prints WIFI_SSID"),
    ("leak2_variable", "prints name (copied from a secret)"),
    ("leak3_early_log", "ESP_EARLY_LOGI() prints WIFI_SSID"),
    ("leak4_puts", "puts() prints WIFI_SSID"),
    ("leak5_subfolder", "cyd/src/net/deep/report.cpp"),
    ("leak6_c_file", "cyd/src/report.c"),
    ("leak7_quiet_commented_out", 'tag "wifi" is not set to ERROR, WARN or NONE'),
    ("leak8_tag_verbose", "is raised to ESP_LOG_VERBOSE"),
    ("x1_variable_chain_password", "prints line (copied from a secret)"),
    ("x2_serial_in_firmware", "firmware/demo/src/lib/net.cpp"),
    ("x3_own_tag_wifi", 'logs under the driver\'s tag "wifi"'),
    ("x4_sta_password_printf", "prints sta.password"),
    ("x5_copied_buffer", "prints buf (copied from a secret)"),
    ("leak9_define_tag_wifi", 'defines a log tag "wifi" of its own'),
    ("leak10_quiet_in_if0", 'tag "wifi" is not set to ERROR, WARN or NONE'),
    ("leak11_event_arrow_ssid", "ESP_LOGI() prints e->ssid"),
    ("leak12_scan_record_dot_ssid", "ESP_LOGI() prints ap.ssid"),
    ("leak13_arduino_log_i", "log_i() prints WIFI_SSID"),
    ("leak14_usbserial", "println() prints WIFI_SSID"),
    ("leak15_ino_file", "firmware/demo/src/demo.ino"),
    ("leak16_tag_array", 'logs under the driver\'s tag "wifi"'),
    ("leak17_level_star_info", 'every tag, "wifi" with them, is raised to ESP_LOG_INFO'),
    ("leak18_print_through_pointer", "println() prints WIFI_SSID"),
]

# fixtures that must come out clean although they look like leaks
PASSES = ["clean", "dead_if0", "clean_lookalikes"]


def test_the_planted_leaks_are_all_listed():
    assert len([n for n, _ in LEAKS if n.startswith("leak")]) == 18
    assert {p.name for p in FIXTURES.iterdir()} == set(PASSES) | {n for n, _ in LEAKS}


@pytest.mark.parametrize("name,expect", LEAKS)
def test_a_planted_leak_fails_the_check(name: str, expect: str) -> None:
    r = run_check(FIXTURES / name)
    assert r.returncode == 1, f"{name}: exit {r.returncode}, output:\n{r.stdout}{r.stderr}"
    assert expect in r.stdout, f"{name}: failed, but not for the planted reason:\n{r.stdout}"


@pytest.mark.parametrize("name", PASSES)
def test_a_clean_fixture_passes(name: str) -> None:
    r = run_check(FIXTURES / name)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ok" in r.stdout


def test_a_root_with_nothing_to_read_is_an_error_not_a_pass(tmp_path: Path) -> None:
    r = run_check(tmp_path)
    assert r.returncode == 2, r.stdout + r.stderr


def test_the_real_tree_is_clean() -> None:
    r = run_check(REPO)
    assert r.returncode == 0, "a Wi-Fi name or password reaches a log call:\n" + r.stdout + r.stderr
    assert "(0 files)" not in r.stdout
