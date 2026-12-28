"""The Arduino controllers and the ESP-IDF displays run ONE bus binding glue file: cyd/src/bus_binding.cpp.

firmware/reactive_core once held a copy of that glue, and the copy kept faults the original had lost (a store whose result
was ignored, an answer sent before the store, a revert that only ran from the loop).  It now compiles the shared file by
reference through bus_binding_glue_canonical.cpp, which sets the few platform differences (the seam named at the top of the
shared file).  These tests read the files as text, because the controllers' build cannot run on the host; the host test
native_bus_binding_nvs_arduino runs the shared file through that same shim.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / "firmware" / "reactive_core"
SHIM = CORE / "src" / "bus_binding_glue_canonical.cpp"


def test_the_controllers_have_no_copy_of_the_glue():
    # a file of that name next to the shim would also be found first by the shim's include of the shared file
    assert not (CORE / "src" / "bus_binding.cpp").exists()
    assert not list((CORE / "src").glob("bus_binding*.cpp.orig"))


def test_the_shim_includes_the_shared_glue_by_reference():
    text = SHIM.read_text()
    assert re.search(r'^#include "bus_binding\.cpp"', text, re.M)
    assert "#include" in text and "bus_binding_core" not in text, "the core has its own shim"


def test_the_shim_sets_the_seam_the_controllers_need():
    text = SHIM.read_text()
    assert re.search(r"^#define BUS_BINDING_SEAM 1", text, re.M)
    assert re.search(r"^#define BUS_BINDING_REVERT_ON_TICK 1", text, re.M)
    assert re.search(r"^#define BUS_BINDING_ERASE_ON_NVS_ERROR 0", text, re.M)
    assert "bus_uri_floor_mqtt(" in text
    # the floor is derived from the store address and the port; the demo shell's MQTT_BROKER is not read
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("*", "/*")))
    assert "MQTT_BROKER)" not in code and "MQTT_BROKER " not in code.replace("MQTT_BROKER_URI", "")


def test_the_shim_does_not_read_a_wifi_config_or_put_cyd_include_on_the_path():
    text = SHIM.read_text()
    code = "\n".join(line for line in text.splitlines() if line.startswith("#include"))
    assert "wifi_config.h" not in code
    # the board defaults are read by path, not by an include directory
    assert '#include "../../../cyd/include/bus_binding_board.h"' in code
    ini = (CORE / "platformio.ini").read_text()
    for name in ("esp32c3", "esp32_relay_base", "office_fan", "office_hepa"):
        env = re.search(r"^\[(?:env:)?%s\]\n(.*?)(?=^\[)" % name, ini, re.M | re.S)
        assert env, name
        assert "cyd/include" not in env.group(1), name


def test_the_shared_file_has_the_seam_and_its_display_defaults():
    text = (ROOT / "cyd" / "src" / "bus_binding.cpp").read_text()
    # without BUS_BINDING_SEAM the display's own headers and floor are used, exactly as before
    assert re.search(r'#else\n#include "bus_binding_board.h"\n#include "wifi_config.h"\n#define BUS_BINDING_FLOOR_MQTT', text)
    assert "#define BUS_BINDING_REVERT_ON_TICK 0" in text
    assert "#define BUS_BINDING_ERASE_ON_NVS_ERROR 1" in text


def test_the_host_test_runs_the_shim_with_a_guard_on_the_include_path():
    ini = (ROOT / "cyd" / "platformio.ini").read_text()
    env = ini[ini.index("[env:native_bus_binding_nvs_arduino]"):]
    env = env[: env.index("\n[env:", 1)]
    assert "bus_binding_glue_canonical.cpp" in env and "bus_binding_canonical.cpp" in env
    assert "-I${PROJECT_DIR}/include" not in env
    assert env.index("nvs_stubs_arduino_guard") < env.index("-I${PROJECT_DIR}/test/nvs_stubs\n")
    guard = ROOT / "cyd" / "test" / "nvs_stubs_arduino_guard"
    for name in ("wifi_config.h", "bus_binding_board.h"):
        assert "#error" in (guard / name).read_text()
