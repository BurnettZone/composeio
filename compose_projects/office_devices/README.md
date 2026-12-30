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

Publish a speed as a ComposeBus state message (global scope):

```sh
mosquitto_pub -h mqtt-broker.local \
  -t 'composeio/global/office_fan/speed' \
  -m '{"ns":"office_fan/speed","type":"state","val":"medium","scope":"global"}'
```

`val` ∈ `off | low | medium | high`. An unknown value is withheld (relays untouched).

## Fail-safe: a lost link and a restart never leave a relay closed

The relays switch a motor on mains, so four settings in the `relay_actuator:` block keep
a relay from being closed by anything but a new speed. A block that names none of them gets
the defaults shown. The two devices set them differently, on purpose (owner's decision,
2026-12-30): the fan keeps the defaults; the air filter returns to its last speed after a
restart and after the 5-minute off.

| key | default | `office_fan` | `office_hepa` | meaning |
|---|---|---|---|---|
| `link_loss_off_s` | `300` | `300` | `300` | After this many seconds without a broker connection every owned relay is open. The link coming back does not close one: only a new speed does. `0` = off. A link that returns within the time changes nothing. |
| `start_open_until_new` | `true` | `true` | `false` | `true`: after any start (power cut, restart, watchdog reset, a live re-fetch, an update) every owned relay stays open until a new speed is set; `default:` is not closed. `false`: the speed the broker holds is applied at the first connect after a start, at any time after it (a restart returns to the last speed); with nothing stored the relays stay open at `default:`. |
| `retained_settle_ms` | `3000` | `3000` | `3000` | A second lock. At a connect that the rules filter (the first after a start when `start_open_until_new` is `true`, every later one when `link_loss_off_s` is above 0), a speed that the broker sends with its "retained" flag set is its stored copy and never closes a relay, however late it comes (the board reads the flag of each message). On top of that, a speed that arrives within this long after such a connect is held back, flag or not (a bridge or broker that hands a stored copy over as if it were new). `0` = no second lock. |
| `resume_after_link_loss` | `false` | `false` | `true` | `false`: after the link-loss rule has opened the relays, a return does not close one; only a new speed does. `true`: the speed the broker then holds is applied, so the device starts again by itself at its last speed. Only a return after the rule fired; a shorter loss is unchanged. No effect when `link_loss_off_s` is `0`. |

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
speed. A link lost for less than 5 minutes changes nothing; if the broker then hands over
a stored speed that differs from the running one, every relay opens. After a link lost for
5 minutes or more (relays opened) a reconnect applies the stored speed, at any time after
the connect (`resume_after_link_loss: true`, as chosen for this device on 2026-12-30). With the key
`false` (the fan) the relays stay open until a speed is newly set. A speed newly published within `retained_settle_ms` of a
reconnect is missed. A mark of a stored speed that cannot be read after a restart is
applied (the first connect is not filtered); after a reconnect it counts as stored.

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
