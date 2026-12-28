#pragma once
/* HOST GUARD, first on the include path of env native_bus_binding_nvs_arduino.  The Arduino controllers must not read a
 * wifi_config.h through a search path (cyd's holds a login, and a controller's own src/wifi_config.h is not the binding's
 * business): if the shared glue file ever includes it in that setting, this build fails. */
#error "the bus binding glue, in the Arduino setting, must not include wifi_config.h"
