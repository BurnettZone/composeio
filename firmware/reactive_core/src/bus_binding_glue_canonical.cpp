/*
 * bus_binding_glue_canonical.cpp — compile the CANONICAL repoint binding GLUE
 * (cyd/src/bus_binding.cpp) by reference, for the Arduino controllers.
 * [SPEC:CXC-REPOINT]
 *
 * There is ONE glue file for every board: the NVS record, the store order, the
 * flag over every writer, the confirm, the revert, the answers.  It was once
 * copied here for the Arduino boards, and the copy kept faults the original had
 * since lost.  It is now compiled from cyd/src through -I${PROJECT_DIR}/../../cyd/src,
 * like bus_binding_canonical.cpp does with the core: reuse by reference, never a
 * copy, never a fork.  (The Arduino package carries nvs.h, esp_timer.h,
 * esp_restart and driver/gpio.h, which is all the glue calls.)
 *
 * What differs between the platforms is the seam named at the top of that file.
 * The values below are the controllers':
 *
 *  - Board constants.  The escape-hatch and captive-portal defaults are read from
 *    cyd/include/bus_binding_board.h by its PATH, not by an include directory:
 *    that directory also holds cyd's wifi_config.h (a file with a login), and it
 *    must not be on a controller's include path.  Defaults: no hatch (pin -1), no
 *    portal.  A controller sets a pin with a build flag, after a bench check.
 *  - The compiled floor.  The broker is the host of BUS_STORAGE_URL plus
 *    MQTT_PORT unless MQTT_BROKER_URI is given (bus_uri_floor_mqtt, host-tested in
 *    bus_uri_selftest.cpp).  MQTT_BROKER, the demo shell's rescue name, is not read.
 *  - The revert.  controller_main.cpp publishes with PubSubClient, which is used
 *    from the loop task only.  So the timer's task does not publish: the elapsed
 *    window is taken by bus_binding_tick(); if the tick has not taken it within
 *    90 seconds (loop() is blocked or hung), the timer's task stores the revert and
 *    restarts without publishing.
 *  - NVS.  The Arduino core has already opened NVS (and erased it on a version
 *    error) before setup(); the glue does not erase.
 *
 * Guarded to the controller (config-fetched) tier, as the core's shim is.
 */
#ifdef CONTROLLER_CONFIG_FETCH

#include <cstdio>

#include "bus_uri.h"
#include "../../../cyd/include/bus_binding_board.h"

#ifndef BUS_STORAGE_URL
#define BUS_STORAGE_URL "http://mqtt-broker.local:8420"
#endif
#ifndef MQTT_PORT
#define MQTT_PORT 1883
#endif

#ifdef MQTT_BROKER_URI
#define BUS_BINDING_FLOOR_EXPLICIT MQTT_BROKER_URI
#else
#define BUS_BINDING_FLOOR_EXPLICIT nullptr
#endif
#define BUS_BINDING_FLOOR_MQTT(out, cap) \
    bus_uri_floor_mqtt((out), (cap), BUS_BINDING_FLOOR_EXPLICIT, BUS_STORAGE_URL, (unsigned)MQTT_PORT)

#define BUS_BINDING_SEAM 1
#define BUS_BINDING_REVERT_ON_TICK 1
#define BUS_BINDING_ERASE_ON_NVS_ERROR 0

#include "bus_binding.cpp"   /* cyd/src via -I */

#endif /* CONTROLLER_CONFIG_FETCH */
