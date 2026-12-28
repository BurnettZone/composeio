#pragma once
/* HOST GUARD (see wifi_config.h in this folder).  The Arduino controllers read the board defaults by the path
 * ../../../cyd/include/bus_binding_board.h from their own shim, and have no cyd/include on their include path. */
#error "the bus binding glue, in the Arduino setting, must not find bus_binding_board.h through an include directory"
