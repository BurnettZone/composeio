# office_devices — headless relay-fan controllers (MIT)

Generic home/office ComposeIO devices — **MIT-publishable**, permissive deps only
(PlatformIO + Arduino-ESP32 + PubSubClient + ArduinoJson). NOT BSG game content.

Two devices this pass, **identical** ESP32-WROOM-32E integrated 4-relay boards (they differ in their fail-safe settings: see the table in the fail-safe section):

| device | namespace (enum) | asset id |
|---|---|---|
| `office_fan`  | `office_fan/speed`  | `office_fan`  |
| `office_hepa` | `office_hepa/speed` | `office_hepa` |

Each is a **headless, config-fetched** leaf: it subscribes ONE semantic enum
namespace (`off | low | medium | high`) and actuates a 3-speed AC tap fan through
the on-board relay bank, with **break-before-make + ~80 ms dead-time** (motor
safety — two speed relays are NEVER closed at once). It holds no logic beyond the
actuator; a bus peer (human or Intelligence) publishes the speed.

The device runs the platform **`reactive_core`** firmware unchanged. At boot it
GETs its `.compose.yaml` from the bus asset store by device id and self-configures
its relay HAL from the `relay_actuator:` block — no baked pins. This project adds
only the **config** (the two `.compose.yaml` + `device.yaml`); the firmware relay
actuator lives in `firmware/reactive_core/` (`relay_actuator.{h,cpp}` +
`controller_config` lowering + the `controller_main` shell wiring).

## Wiring (verified, locked)

- Powered externally at **12 V DC** (browns out on FTDI serial power alone).
- Relays, **active-HIGH** (energize on GPIO HIGH):
  `RY1=GPIO32` (spare) · `RY2=GPIO33` · `RY3=GPIO25` · `RY4=GPIO26`.
- Fan speed tap: **low=RY2 · medium=RY3 · high=RY4**. `off` = all relays open.
  No master relay (a speed-tap fan does not need one).

## 1. Publish each config to the bus asset store (do this BEFORE boot)

The bus master asset store is `$COMPOSEIO_FW_STORAGE_URL` (`mqtt-broker.local`).

```sh
# office_fan
curl -X PUT --data-binary \
  @compose_projects/office_devices/office_fan/office_fan.compose.yaml \
  $COMPOSEIO_FW_STORAGE_URL/api/v1/assets/displays/office_fan.compose.yaml

# office_hepa
curl -X PUT --data-binary \
  @compose_projects/office_devices/office_hepa/office_hepa.compose.yaml \
  $COMPOSEIO_FW_STORAGE_URL/api/v1/assets/displays/office_hepa.compose.yaml
```

## 2. Flash the firmware (physical board — architect/David runs this)

`reactive_core` is the platform firmware, built from `composeio/firmware/reactive_core`.
The board has **no native USB** — flash over an **external FTDI** (TX/RX crossed) on
`$OFFICE_RELAY_SERIAL_PORT` (host overlay; the flash guard refuses when it is unset), in **MANUAL download mode** (tie `IO0`→`GND`, tap `EN`),
because the FTDI auto-reset is unreliable. Flash the two boards **one at a time** on
the shared FTDI cable.

```sh
cd composeio/firmware/reactive_core

# office_fan  (env bakes -DDISPLAY_DEVICE_ID="office_fan")
pio run -e office_fan -t upload    # port = $OFFICE_RELAY_SERIAL_PORT (host overlay)
pio device monitor --port "$OFFICE_RELAY_SERIAL_PORT" -b 115200

# office_hepa (env bakes -DDISPLAY_DEVICE_ID="office_hepa")
pio run -e office_hepa -t upload    # port = $OFFICE_RELAY_SERIAL_PORT (host overlay)
```

WiFi creds: drop a `firmware/reactive_core/src/wifi_config.h` (gitignored) with
`#define WIFI_SSID/WIFI_PASS`, or pass them via `PLATFORMIO_BUILD_FLAGS`. The env
already sets `MQTT_PORT=1883` and `BUS_STORAGE_URL=$COMPOSEIO_FW_STORAGE_URL`.

## 3. Drive it (any bus peer — human or Intelligence)

Publish a speed as a ComposeBus state message (global scope). Publish every speed with
`-r` (retained), `off` included:

```sh
mosquitto_pub -h mqtt-broker.local -r \
  -t 'composeio/global/office_fan/speed' \
  -m '{"ns":"office_fan/speed","type":"state","val":"medium","scope":"global"}'
```

`val` ∈ `off | low | medium | high`. An unknown value is withheld (relays untouched).

On `office_hepa` every speed, `off` included, must be published with `-r`. The board
returns to the last speed the broker has **stored**; a speed published without `-r` is not
stored, so the older stored speed comes back at the next reconnect (for example a `high`
that was stored, then a live `off` without `-r`: after a short loss the filter starts again
at `high`). On `office_fan` a stored speed is never applied at a start, but `-r` is not free there: a speed published with `-r` during a short loss is a
different stored copy at the return, and it opens the running fan (see the fail-safe section).

## Fail-safe: with the defaults, a lost link and a restart never leave a relay closed

The relays switch a motor on mains, so four settings in the `relay_actuator:` block keep
a relay from being closed by anything but a new speed, unless a block says `apply`. A block
that names none of them gets the defaults shown. The two devices set them differently, on
purpose (owner's decision, 2026-12-30): the fan keeps the defaults; the air filter returns
to its last stored speed after a restart and at every reconnect (after a short loss and after the
5-minute off).

| key | default | `office_fan` | `office_hepa` | meaning |
|---|---|---|---|---|
| `link_loss_off_s` | `300` | `300` | `300` | A whole number 0..86400. After this many seconds without a broker connection every owned relay is open. Where `stored_speed_at_return` is `open`, the link coming back does not close one: only a new speed does. `0` = off: no relay is opened for a lost link (what a return does follows `stored_speed_at_return` alone). A link that returns within the time: the running speed stays, unless the broker then hands over a different stored speed, which opens every relay under `open` (the fan) and is applied under `apply` (the air filter). The 5 minutes count from when the board notices the loss: on a silent loss (a cable pulled, a router switched off) the MQTT library's keepalive can add about 30 s, so a relay can stay closed for about 5 min 30 s. |
| `stored_speed_at_start` | `open` | `open` | `apply` | What a stored speed (the one the broker holds) does at the first connect after a start (power cut, restart, watchdog reset, a live re-fetch, an update). `open`: it never closes a relay; every owned relay stays open until a new speed is set, and `default:` is not closed. `apply`: the speed the broker holds is applied (break-before-make) at the first connect, at any time after it (a restart returns to the last stored speed); with nothing stored the relays stay open at `default:`. |
| `stored_speed_at_return` | `open` | `open` | `apply` | The same, at every later connect, after a short loss and after the link-loss off alike. `open`: a stored speed never closes a relay (an equal one changes nothing, a different one opens every relay). `apply`: the speed the broker holds is applied (open all, dead-time, then close the one relay), and nothing is held back by the second lock. |
| `retained_settle_ms` | `3000` | `3000` | `3000` | A whole number 0..60000. A second lock. It applies only at a connect whose key is `open` (the first after a start when `stored_speed_at_start` is `open`; every later one when `stored_speed_at_return` is `open`, whatever `link_loss_off_s` is). At such a connect a speed that the broker sends with its "retained" flag set is its stored copy and never closes a relay, however late it comes (the board reads the flag of each message). On top of that, a speed that arrives within this long after such a connect is held back, flag or not (a bridge or broker that hands a stored copy over as if it were new). `0` = no second lock. |

`link_loss_off_s`, `retained_settle_ms` and `dead_time_ms` (0..60000, default 80) are each a plain
whole decimal number in range: digits only, without quotes, sign, point, underscore or leading zero.
Anything else (`0.4`, `-0.4`, `nan`, `5m`, `1_000`, `off`, an empty value, a list, a quoted
number) is a refused config, never read as 0 or as the default; a missing key is the default.
The board and the Python parser give the same verdict for the forms the host tests list, not for
every possible input. Known differences: a quoted key (`"link_loss_off_s": "0"`) and a quoted
value on the next line of a flow map are refused by Python, but the board reads the number (0
turns the rule off); one of the three keys with a quoted value outside the `relay_actuator:` block,
or in a comment after an apostrophe, is refused by the board (it drives nothing) and accepted by
Python.

Two limits. `dead_time_ms: 0` is legal and leaves no pause: the break and the make follow within
one pass, faster than a relay moves; both config files use 80. A board that can never create the
task or the lock of the 5-minute rule restarts for ever and never reaches the broker; the relays
stay open, and only the serial port recovers it.

A speed that arrived just before the link dropped, while its relay was still waiting for the
dead time, is not a new speed at the return: at every connect after the first, a relay that
was waiting to close is cancelled and every relay is open (both keys). The same speed sent
again then closes its relay.

If the board cannot create the task or the lock of the 5-minute rule, it says so on the
serial line, waits a second and restarts; no relay is driven until then.

Each of the two stored-speed keys is exactly `open` or `apply`, in lower case. Any other
value is a refused config (the board drives no relay from that file; the Python parser
raises an error); it is never read as `open` or as `apply`. A key that is missing is
`open`. The old names of these two settings are not read: a file that still has one is
read as if the key were missing, so both keys stay at `open`.

What this means in use, for `office_fan`: a speed that is stored on the broker (published
with `-r`) is **not** applied when the board starts or reconnects, whenever the broker
hands it over; publish the speed again after the board is up. A speed published while the
board is within `retained_settle_ms` of a connect is missed and leaves the relays open. A
source that sends an unchanged speed again as a live message (not as a stored copy) is
setting a speed: after a start or a lost link it closes a relay. A copy that reaches the
board through a bridge that clears the flag, later than `retained_settle_ms`, does the
same. A live re-fetch (section 4) restarts the board, so it opens the relays too.

What it means for `office_hepa`: after a restart (also a live re-fetch) the board applies
the speed the broker holds, at 1 s or 12 s after the connect alike; with nothing stored it
stays off. Without a broker it stays off, and a connect after 10 minutes applies the stored
speed. At every later reconnect (`stored_speed_at_return: apply`, as chosen for this device
on 2026-12-30) the stored speed is applied: after a link lost for less than 5 minutes (an
equal one changes nothing; a different one is applied, relays opened first), and after 5
minutes or more (relays opened by the rule) alike. `office_fan` keeps `open`: after the
5-minute off its relays stay open until a speed is newly set, and a different stored speed
after a short loss opens them. A mark of a stored speed that cannot be read counts as
stored at `office_fan`; at `office_hepa` it is applied, after a restart and at a reconnect.

## 4. Live re-fetch / reconfigure (no power-cycle)

Edit a `.compose.yaml`, re-PUT it (step 1), then publish a **truthy** command to the
device's reload namespace. The device acks and re-runs its boot config-fetch,
re-lowering the relay HAL — no reflash, no power-cycle.

```sh
# per-device
mosquitto_pub -h mqtt-broker.local \
  -t 'composeio/global/_device/office_fan/restart' \
  -m '{"ns":"_device/office_fan/restart","type":"state","val":true,"scope":"global"}'

# broadcast to every reactive_core device
mosquitto_pub -h mqtt-broker.local \
  -t 'composeio/global/_device/restart' \
  -m '{"ns":"_device/restart","type":"state","val":true,"scope":"global"}'
```

Ack: `_device/<id>/status` → `"restarting"`. A 3 s post-boot guard drops a
re-delivered/retained command so the device cannot restart-loop.

## Deferred (clean seams left; NOT built)

- **Reactive sensor rules** (e.g. HEPA speed derived from a particulate namespace):
  a future local `ReactiveCore` binding would compute and publish the SAME
  `<device>/speed` enum this actuator already subscribes — no change to the
  actuator. Seam noted in each `.compose.yaml`.

## Tests (broker-free, host-runnable)

- Firmware: `cd firmware/reactive_core && pio run -e native_test && .pio/build/native_test/program`
  (relay break-before-make + dead-time + config lowering + reload handler); the fail-safe
  rules alone, with a simulated clock: `pio run -e native_relay_failsafe &&
  .pio/build/native_relay_failsafe/program`.
- Python: `cd python && PYTHONPATH=. python3 -m pytest tests/render/test_relay_actuator.py`
  (the `relay_actuator:` parser + the two real configs).
