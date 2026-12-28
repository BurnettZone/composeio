"""The round-S3 board (env round_s3): what its files must say, checked without a board or a build.

  * the env cannot flash by accident: no upload port, a pinned expected serial, the guard script first;
  * the generated sdkconfig.round_s3 holds every line of its defaults and none of the camera-picture components;
  * the CMake branch builds the same sources as the other band-tier board plus its own board file, and the two Wi-Fi
    settings exist for this board only;
  * the board file keeps no unused counters and no aborting error check; its behaviour is NOT checked here but by running it on the
    host against stand-ins for the driver calls (env native_round_s3_board; the tests below only say that this env exists and
    what it compiles); the main task runs on core 0, as on the other boards (it is NOT left unpinned);
  * the scene lies inside the circle;
  * the backlight limit is no more than half.
"""
from __future__ import annotations

import configparser
import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
CYD = REPO / "cyd"
INI = CYD / "platformio.ini"
CMAKE = CYD / "src" / "CMakeLists.txt"


def _ini():
    cp = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=(";",),
                                   comment_prefixes=(";", "#"), strict=False)
    cp.read(INI)
    return cp


def _branch(name: str) -> str:
    """The text of `if(NAME) ... endif()` in the top-level CMake file."""
    text = CMAKE.read_text(encoding="utf-8")
    start = text.index(f"\nif({name})\n")
    return text[start:text.index("\nendif()\n", start)]


def _sources(branch: str) -> list[str]:
    block = branch[branch.index("SRCS"):branch.index("INCLUDE_DIRS")]
    return re.findall(r'^\s+"([^"]+\.cpp)"', block, re.M)


def test_env_has_no_port_and_pins_the_expected_serial():
    cp = _ini()
    assert cp.has_section("env:round_s3")
    section = dict(cp.items("env:round_s3"))
    assert "upload_port" not in section and "monitor_port" not in section
    assert section["custom_flash_expect_env"].strip() == "ROUND_S3_EXPECT_SERIAL"
    assert "pio_flash_guard.py" in cp.get("env", "extra_scripts").split()[0]
    assert "extends" not in section                           # no env of another board to inherit a port from


def test_sdkconfig_is_what_the_defaults_give():
    defaults = (CYD / "sdkconfig.round_s3.defaults").read_text().splitlines()
    generated = set((CYD / "sdkconfig.round_s3").read_text().splitlines())
    assert "# Automatically generated file. DO NOT EDIT." in generated
    for line in defaults:
        if not line.startswith("CONFIG_"):
            continue
        key, _, value = line.partition("=")
        want = f"# {key} is not set" if value == "n" else line
        assert want in generated, f"{line} is in the defaults but not in the generated file"


def test_sdkconfig_has_no_camera_picture_components():
    for name in ("sdkconfig.round_s3", "sdkconfig.round_s3.defaults"):
        for line in (CYD / name).read_text().splitlines():
            assert not line.startswith(("CONFIG_MDNS_", "CONFIG_JPEG", "CONFIG_ESP_NEW_JPEG")), (name, line)


def test_cmake_branch_matches_the_other_band_tier_board_plus_its_own_file():
    round_s3 = [s for s in _sources(_branch("ROUND_S3")) if not s.startswith("boards/")]
    waveshare = [s for s in _sources(_branch("WAVESHARE_C6")) if not s.startswith("boards/")]
    assert round_s3 == waveshare and len(round_s3) > 40
    assert "boards/round_s3_gc9b72.cpp" in _sources(_branch("ROUND_S3"))
    text = CMAKE.read_text()
    assert text.index("\nif(ROUND_S3)\n") < text.index('if(NOT IDF_TARGET STREQUAL "esp32")')
    assert 'CXC_DEVICE_PREFIX="rs3"' in _branch("ROUND_S3")


BOARD = CYD / "src" / "boards" / "round_s3_gc9b72.cpp"


def test_main_task_is_on_core_0_as_on_the_other_boards():
    """The main task is pinned to core 0, which is the default of the other S3 board (hosyond_s3); it is not pinned to core 1 and it is
    not left unpinned.  The defaults file of this board holds no affinity line, so the generated file shows the default."""
    for line in (CYD / "sdkconfig.round_s3.defaults").read_text().splitlines():
        assert not line.startswith("CONFIG_ESP_MAIN_TASK_AFFINITY"), line
    for name in ("sdkconfig.round_s3", "sdkconfig.hosyond_s3"):
        lines = (CYD / name).read_text().splitlines()
        assert "CONFIG_ESP_MAIN_TASK_AFFINITY_CPU0=y" in lines and "CONFIG_ESP_MAIN_TASK_AFFINITY=0x0" in lines, name


def test_board_file_has_no_unused_counters_or_entry_points():
    """What this holds: a few names of code that was removed because nothing called it stay out.  Nothing about behaviour."""
    text = BOARD.read_text(encoding="utf-8")
    for word in ("RoundS3Stats", "g_stats", "round_s3_stats", "round_s3_flush", "round_s3_actual_khz", "set_te_pacing",
                 "round_s3_display.h", "ESP_ERROR_CHECK"):
        assert word not in text, word
    assert not (CYD / "include" / "round_s3_display.h").exists()


def test_the_host_test_of_the_board_file_exists_and_compiles_the_whole_file():
    """What this holds: the env is there, builds only the self-test, and the self-test includes the board file itself and not a copy.
    That the file behaves is shown by running the env (pio run -e native_round_s3_board -t exec), not by this test."""
    section = dict(_ini().items("env:native_round_s3_board"))
    assert section["platform"].strip() == "native"
    assert "round_s3_board_selftest.cpp" in section["build_src_filter"] and "round_s3_gc9b72.cpp" not in section["build_src_filter"]
    assert "-iquote ${PROJECT_DIR}/test/round_s3_host" in section["build_flags"]
    selftest = (CYD / "src" / "round_s3_board_selftest.cpp").read_text(encoding="utf-8")
    assert '#include "boards/round_s3_gc9b72.cpp"' in selftest
    for header in ("driver/gpio.h", "driver/ledc.h", "driver/spi_master.h", "esp_heap_caps.h", "esp_log.h", "esp_timer.h", "esp_wifi.h",
                   "freertos/FreeRTOS.h", "freertos/task.h", "wifi_config.h"):
        assert (CYD / "test" / "round_s3_host" / header).is_file(), header


def test_wifi_settings_belong_to_this_board_only():
    text = CMAKE.read_text()
    for flag in ("CXC_WIFI_TUNING", "CXC_WIFI_CONNECT_STRONGEST"):
        assert text.count(flag) == 1 and flag in _branch("ROUND_S3"), flag
    wifi = (CYD / "src" / "wifi.cpp").read_text()
    # the statement that acts must sit inside its own #ifdef ... #endif, so that no other board's build changes
    for flag, statement in (("CXC_WIFI_TUNING", r"wifi_tune_init_config\(&cfg\);"),
                            ("CXC_WIFI_CONNECT_STRONGEST", r"scan_method = WIFI_ALL_CHANNEL_SCAN;")):
        assert re.search(rf"#ifdef {flag}\n(?:(?!#endif).)*?{statement}", wifi, re.S), flag


def _boxes(node):
    if isinstance(node, dict):
        if all(k in node for k in ("x", "y", "w", "h")):
            yield node
        for value in node.values():
            yield from _boxes(value)
    elif isinstance(node, list):
        for value in node:
            yield from _boxes(value)


def _corner_outside(box: dict, dia: int) -> bool:
    x0, y0, x1, y1 = box["x"], box["y"], box["x"] + box["w"], box["y"] + box["h"]
    return any((2 * x - dia) ** 2 + (2 * y - dia) ** 2 > dia ** 2 for x in (x0, x1) for y in (y0, y1))


def test_scene_lies_inside_the_circle():
    scene = yaml.safe_load((CYD / "configs" / "round_status.compose.yaml").read_text())
    assert scene["design"]["width"] == scene["design"]["height"] == 360
    boxes = [b for b in _boxes(scene["widgets"]) if b.get("id") != "scene"]
    assert len(boxes) >= 10
    outside = [b["id"] for b in boxes if _corner_outside(b, 360)]
    assert not outside, f"outside the round panel: {outside}"


def test_backlight_limit_is_at_most_half():
    header = (CYD / "include" / "round_s3_panel.h").read_text()
    limit = int(re.search(r"kRoundS3BlMax\s*=\s*(\d+)", header).group(1))
    default = int(re.search(r"kRoundS3BlDefault\s*=\s*(\d+)", header).group(1))
    assert default <= limit <= 128                           # that the board file never gives the PWM more is run in native_round_s3_board


@pytest.mark.parametrize("name", ["round-s3.descriptor.yaml"])
def test_descriptor_has_the_keys_of_the_other_boards(name):
    folder = REPO / "docs" / "board-bringup"
    mine = yaml.safe_load((folder / name).read_text())
    other = yaml.safe_load((folder / "waveshare-c6-lcd147.descriptor.yaml").read_text())
    assert list(mine) == list(other)
    assert mine["flash"]["cmd"].endswith("--upload-port <port>")
