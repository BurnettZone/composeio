# Board note: ESP32-S3 SuperMini class board with a round GC9B72 360x360 SPI panel

**GC9B72 360x360 round panel over SPI, no touch, ESP32-S3, 4 MB flash, optional 2 MB PSRAM.**

A band-tier board like the classic CYD: the engine renders 16-line bands, and the board sends each band as one window as wide as
its widest row, so the corners outside the circle (about a fifth of the square) are not sent. Everything above the board seam is
the CYD's, unchanged. Env `round_s3`, device id `rs3-<last 3 bytes of the base MAC>`, scene `cyd/configs/round_status.compose.yaml`.

**Status: built, and its decisions host-tested; this exact version has not been on a board.** Section 5 lists what only a board
can show.

---

## 1. Parts and wiring

| part | what |
|---|---|
| board | an ESP32-S3 SuperMini class board: 4 MB quad flash, native USB (no USB-to-serial chip), optional 2 MB in-package quad PSRAM; the board boots without PSRAM |
| panel | a round 360x360 module with a GC9B72 controller, 4-wire SPI, RGB565, backlight on its own pin; no touch |

| module pad | GPIO | note |
|---|---|---|
| SCL (SCLK) | 12 | SPI2 IOMUX route |
| SDA (MOSI) | 11 | SPI2 IOMUX route |
| CS | 10 | SPI2 IOMUX route |
| DC | 9 | high = data, low = command |
| RST | 8 | active low; the firmware does a hardware reset |
| BL | 5 | LEDC PWM, active high through the module's transistor |
| TE | 4 | tearing-effect output; optional (see 4) |

SCLK 12, MOSI 11 and CS 10 are the S3's SPI2 IOMUX pins, which is what allows the 80 MHz clock; the GPIO matrix tops out at 40 MHz.
GPIO 0, 3, 45 and 46 are strapping pins, 19 and 20 are the native USB, and 26 to 32 belong to the in-package flash and PSRAM:
none of them is used. GPIO 48 and 2 (an LED on some boards) are driven low at start. All of this is in
`cyd/include/round_s3_panel.h`; for another wiring, change that file and rebuild.

## 2. Settings and build

The build needs `cyd/include/wifi_config.h` (ignored by git): the network name and password, the storage address and the broker
address. Either copy `cyd/include/wifi_config.h.example` and edit it, or write it from a file of `key: value` lines:

```bash
python3 cyd/tools/gen_wifi_config.py /path/to/settings.txt
```

with the keys `wifi_ssid`, `wifi_password`, `bus_storage_url` and `mqtt_broker_uri`. The tool prints macro names only, never a
value; it stops, naming the key, when one is missing or empty; it writes only a path git ignores; and it replaces an existing
file only if it wrote that file or you pass `--force`. The build itself stops when a setting is empty or malformed (a network
name of 1 to 32 characters, a password of 8 to 63, `http://` or `https://` for the storage address, `mqtt://` or `mqtts://` for
the broker).

```bash
cd cyd
pio run -e round_s3                          # build
pio run -e native_round_s3_rules -t exec     # the host test
```

`sdkconfig.round_s3` is generated from `sdkconfig.defaults`, `sdkconfig.s3.defaults` and `sdkconfig.round_s3.defaults` by the
build; change the defaults, not the generated file.

## 3. Flashing

The env sets no upload port. The flash guard (`python/scripts/pio_flash_guard.py`) refuses an upload unless you name the port with
`--upload-port`, the host overlay sets `FLASH_DENY_SERIALS`, the port's USB serial is not on that list, and `ROUND_S3_EXPECT_SERIAL`
holds the USB serial of the board you mean to write. Read a serial passively (see RUNBOOK.md); `esptool chip-id` resets the board and is
not an identity check.

```bash
cd cyd
pio run -e round_s3 -t upload --upload-port <port>
pio device monitor -e round_s3
```

## 4. How it works

| part | what it does |
|---|---|
| circle | pixel (x,y) is shown when its centre is inside the circle: (2x+1-360)^2 + (2y+1-360)^2 <= 360^2, in integers. A band's window runs from the leftmost to the rightmost visible pixel of its rows |
| push | the window's rows are copied, top row first, into one of two 14,400-byte internal DMA buffers and queued; the call returns while the DMA runs, so the next band is rendered during the transfer |
| TE | for 300 ms at start the firmware looks for 1 to 240 rising edges per second on the TE pad. If it finds them, a band that starts at row 0 waits (up to 40 ms) for an edge; if not, it is sent at once. A partial repaint that starts below row 0 gets no TE wait in either case |
| clock | the init table runs at 20 MHz, then the SPI is moved to 80 MHz |
| backlight | LEDC PWM at 5 kHz, 8 bit. The duty is limited to 128 of 255 (half) for every value `set_backlight` is given; nothing in this firmware lets a scene or the bus set the backlight. The limit is a precaution: a small panel at full backlight from USB power gets warm, which shortens its life; it is not a measured hard limit |
| Wi-Fi | the station scans every channel and the Wi-Fi driver, told to sort by signal, joins the strongest access point of its network name; no code of ours picks one. With PSRAM found, the driver gets 16 static / 48 dynamic receive and 32 transmit buffers and a block-ack window of 16, with the TCP window of 46,080 bytes set in `sdkconfig.round_s3.defaults`; without PSRAM it keeps the engine's 4/8/8 and 4. **For a chip without PSRAM you must also set `CONFIG_LWIP_TCP_WND_DEFAULT` to 2880 in `sdkconfig.round_s3.defaults` and rebuild**: the TCP window is a build setting and 46,080 bytes with small buffers is slower than a small window |
| failures | every call that can fail is checked, except the result of `gpio_set_level` in `dc_cb` (the driver calls it before each transfer; the pin is a constant set up earlier, so a failure is not expected), and what a failure does depends on the call. **The panel stays dark** (start-up stops, the error is logged and there is no `ready` line) when the reset line or the output pins, the SPI bus, either SPI device, a transfer of the init table or a bounce buffer fails. **The panel stops updating** (logged once) when the SPI queue refuses an entry or a result fails; a band is then dropped at once and a frame start or end waits for nothing. **A warning is logged, and the panel goes on**, for an LED pin that cannot be set low, the TE pin (frames are then sent without a TE wait), removing the init-clock SPI device (the panel keeps the start-up clock) and a backlight duty call (logged the first time only). **An error is logged** (`backlight PWM not set up`) when the backlight PWM cannot be set up: the backlight stays off and the panel goes on updating, in the dark. Reading the actual SPI clock is not logged: only the `ready` line uses it. In every case the rest of the firmware keeps running. A transfer the driver refuses is not counted as sent. The rules are in `push_allowed` and the transfer counter of `round_s3_rules.h` |
| init table | the panel's register list is the one in LovyanGFX 1.3.1 for this controller, byte for byte; see `cyd/NOTICE` for its origin and the licence texts |

## 5. What the host test covers and what only a board shows

Host test of the board file (`native_round_s3_board`, `cyd/src/round_s3_board_selftest.cpp`): the board file is compiled whole and run against stand-ins
for the ESP-IDF calls it makes (`cyd/test/round_s3_host/`). Each kind of driver call, each call of that kind in turn, is made to fail during start-up and while frames
are drawn; required each time: no hang, no transfer queued after a failure that stops the panel, the log lines above, and no transfer, slot or buffer changed while
it was still queued. The test checks how many calls are made, their order after a failure and the buffers, not what is sent. The stand-ins hold the logic of the file; they cannot show the real driver's timing, DMA, clock or error codes, the DC level on a command byte, the window, the row source offset or the TE wait (TE is never present in the test).

Host test of the rules (`native_round_s3_rules`): the visible pixels of every row against a floating-point circle; the window of every band; the order
rows are copied (top row first, row by row, no byte twice or missed); valid bands, frame start and end; the backlight limit and its
duty; when a TE signal counts as present; the Wi-Fi buffer counts and their rule; when a push may happen and how transfers are counted
(a refused transfer is not counted as sent, counters that wrap); the
settings check; the init table's length, sum and hash against the LovyanGFX file, and that it can be walked to its end.

Only a board can show:

| check | what to look for | seen |
|---|---|---|
| panel starts | the boot splash appears; no blank or white panel | not yet |
| colour order | a red, a green and a blue area show as red, green, blue (an endian or RGB/BGR mistake swaps them); `kRoundS3Madctl` and the init table's COLMOD entry are the places to look | not yet |
| inversion | black is black, not white (`p_cmd(0x20)` sets inversion off; some modules want it on) | not yet |
| round clipping | nothing is cut at the rim, no stripe at an edge, no pixels outside the circle that should be dark | not yet |
| column or row offset | the picture is centred on the glass, not shifted (this code sets no column or row offset; a module that needs one would shift the picture) | not yet |
| TE and tearing | the log says whether TE was found; with it, a whole-frame repaint (it starts at row 0) shows no tear line. A partial repaint that does not start at row 0 (a value that changes alone below the first band) gets no TE wait, so a tear line there is a limit of this code, not a fault | not yet |
| 80 MHz | the log says `SPI 80000 kHz`; a speckled or dropped picture at 80 MHz means the wiring is too long or off the IOMUX pins | not yet |
| backlight | the backlight comes on once the first picture is up and the panel is bright enough at half of full scale; if it stays off, the log holds `backlight PWM not set up` (the limit itself is tested on the host) | not yet |
| Wi-Fi | one `Connected -- IP:` line, then the scene; the buffer line says PSRAM found or not | not yet |
| chip without PSRAM | the buffer line says `no PSRAM` (4/8/8, window 4) after you set `CONFIG_LWIP_TCP_WND_DEFAULT` to 2880 and rebuilt; the scene still arrives | not yet |
| failed calls | a failed call is logged (`bounce buffers missing`, `SPI queue failed`, `SPI result failed`, `SPI start-up failed`, `init table not sent`, `reset line not driven`, `pins not set`, `backlight PWM not set up`, `LED pin ... not set low`, `TE pin not set up`, `SPI device not removed`, `backlight duty not set`), while Wi-Fi and the bus go on; the panel stays dark or stops updating for the first group and keeps going for the rest, the PWM set-up error included (the backlight then stays off; the table at `failures` above). The host test runs the board file against stand-ins that fail each call in turn (not `gpio_set_level` in `dc_cb`, which the stand-ins never call); the real driver failing for real (a refused queue entry, a missing buffer, a refused device) is shown only by a board or a forced failure | not yet |
| scene | `round_status` fits inside the circle on the glass | not yet |
| long run | the picture keeps updating over hours; the board stays cool to the touch | not yet |
